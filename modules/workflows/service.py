"""Workflow definitions (E3.3): drafts, publishing and retiring.

A workflow is edited as a draft and runs as a published version, a copy of
the draft that never changes again. Publishing makes the next version;
retiring stops new instances and keeps every version, as running instances
stay on theirs.

The organisation always comes from the token. Another organisation's workflow
is a 404.
"""

import json
from functools import lru_cache
from typing import Any, Optional

from fastapi import status
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from common import i18n
from common.dto import Page
from common.errors import AppError, CodedHTTPException
from common.fingerprint import fingerprint, wanted_by
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.dashboards import service as dashboards_service
from modules.data_tables import repository as data_tables_repository
from modules.data_tables import service as data_tables_service
from modules.employees import repository as employees_repository
from modules.forms import access as form_access
from modules.forms import behaviour, logic
from modules.forms import repository as forms_repository
from modules.forms.dto import CHOICE_TYPES, DISPLAY_TYPES, read_config
from modules.forms.model import PublishedForm, VersionField
from modules.roles import repository as roles_repository
from modules.shared.lookup import scope
from modules.units import repository as units_repository

from . import checks, context, repository, simulator
from .document import WorkflowDocument
from .dto import (
    AffectedDashboard, AffectedRead, AffectedWorkflow, FormFieldsRead, HiddenFieldRead, InputsRead, IssueRead, QuestionRead, ReferencesRead,
    SimulationRead, SimulationRequest, VersionRead, VersionSummary,
    WorkflowCreate, WorkflowRead, WorkflowSummary, WorkflowUpdate,
)
from .model import Workflow, WorkflowVersion

MAX_DOCUMENT_KB = 512


# --- reading ---------------------------------------------------------------------


def draft_etag(row: Workflow) -> str:
    # with the status: publishing from a page opened before it was retired
    # would put it live again without anyone knowing
    return fingerprint({
        "name": row.name, "description": row.description, "document": row.draft, "status": row.status,
    })


def _same(a: dict, b: dict) -> bool:
    # not ==, which takes a rule's 1 and true for the same
    return fingerprint(a) == fingerprint(b)


def has_unpublished_changes(row: Workflow) -> bool:
    return row.current_version is None or not _same(row.draft, row.current_version.document)


def _summary(row: Workflow) -> dict[str, Any]:
    return {
        "id": row.id, "name": row.name, "description": row.description, "status": row.status,
        "version": row.current_version.number if row.current_version is not None else None,
        "created_by": row.created_by, "created_at": row.created_at, "updated_at": row.updated_at,
    }


def _read(row: Workflow) -> WorkflowRead:
    return WorkflowRead(
        **_summary(row), document=row.draft, draft_etag=draft_etag(row),
        has_unpublished_changes=has_unpublished_changes(row),
    )


def _get(db: Session, workflow_id: int, employee: EmployeePrincipal) -> Workflow:
    row = repository.get_workflow(db, workflow_id, employee.organisation_id)
    if row is None:
        raise AppError(404, "workflows.not_found")
    return row


def list_workflows(
    db: Session, employee: EmployeePrincipal, *, status: Optional[str], q: Optional[str], limit: int, offset: int
) -> Page[WorkflowSummary]:
    rows, total = repository.list_workflows(
        db, employee.organisation_id, status=status, q=q, limit=limit, offset=offset
    )
    return Page(items=[WorkflowSummary(**_summary(r)) for r in rows], total=total, limit=limit, offset=offset)


def get_workflow(db: Session, workflow_id: int, employee: EmployeePrincipal) -> WorkflowRead:
    return _read(_get(db, workflow_id, employee))


def _version(db: Session, workflow_id: int, number: int, employee: EmployeePrincipal) -> WorkflowVersion:
    row = _get(db, workflow_id, employee)
    version = repository.get_version(db, row.id, number, employee.organisation_id)
    if version is None:
        raise AppError(404, "workflows.version_not_found")
    return version


def _version_summaries(
    db: Session, versions: list[WorkflowVersion], employee: EmployeePrincipal
) -> list[dict[str, Any]]:
    """With who published each, by name: one query for them all, and only for
    people of the caller's organisation."""
    ids = {v.published_by for v in versions} - {None}
    names = employees_repository.names_in_organisation(db, sorted(ids), employee.organisation_id)
    return [
        {
            "number": v.number, "published_at": v.published_at, "published_by": v.published_by,
            "published_by_name": names.get(v.published_by),
        }
        for v in versions
    ]


def list_versions(db: Session, workflow_id: int, employee: EmployeePrincipal) -> list[VersionSummary]:
    row = _get(db, workflow_id, employee)
    versions = repository.list_versions(db, row.id, employee.organisation_id)
    return [VersionSummary(**summary) for summary in _version_summaries(db, versions, employee)]


def get_version(db: Session, workflow_id: int, number: int, employee: EmployeePrincipal) -> VersionRead:
    version = _version(db, workflow_id, number, employee)
    [summary] = _version_summaries(db, [version], employee)
    return VersionRead(**summary, document=version.document)


# --- what the builder shows of other rows ----------------------------------------


def get_references(
    db: Session, workflow_id: int, employee: EmployeePrincipal, *, version: Optional[int]
) -> ReferencesRead:
    """The names of what the draft, or a published version, refers to by id.
    Anyone who edits a draft can write any id in it, so a name is given only
    where the pickers would show it to the caller (shared/lookup). Any other id,
    of another organisation or not, is left out like one that doesn't exist."""
    if version is None:
        document = _get(db, workflow_id, employee).draft
    else:
        document = _version(db, workflow_id, version, employee).document
    used = checks.ids_used(WorkflowDocument.model_validate(document))

    def names(kind: str, of: Any, **limits: Any) -> dict[int, str]:
        return of.names_in_organisation(db, sorted(used.get(kind, ())), employee.organisation_id, **limits)

    return ReferencesRead(
        forms=names("form", forms_repository) if form_access.can_read_all_forms(employee) else {},
        roles=names("role", roles_repository),
        units=names("unit", units_repository, within=scope.visible_units(employee)),
        employees=names("employee", employees_repository, unit_ids=scope.employee_units(employee)),
        workflows=names("workflow", repository),
        tables=_table_names(db, used.get("table", set()), employee),
    )


def _table_names(db: Session, ids: set[int], employee: EmployeePrincipal) -> dict[int, str]:
    if not ids:
        return {}
    found = data_tables_repository.get_tables(db, sorted(ids), employee.organisation_id)
    return {i: t.name for i, t in found.items() if data_tables_service.may_reach(t, employee)}


def get_inputs(db: Session, workflow_id: int, employee: EmployeePrincipal) -> InputsRead:
    """Of the version that runs, as that is what another workflow starts."""
    row = _get(db, workflow_id, employee)
    if row.status != "live" or row.current_version is None:
        raise AppError(409, "workflows.not_live")
    document = WorkflowDocument.model_validate(row.current_version.document)
    trigger = next(n for n in document.nodes if n.type == "trigger").config
    refs = [
        context.parse_ref(path) for node in document.nodes for _, rule in checks._rules_of(node)
        for path in context.paths(rule) if path is not None
    ]
    return InputsRead(
        workflow_id=row.id, version=row.current_version.number, form_id=trigger.form_id,
        starts_by_itself=bool(trigger.events),
        inputs=sorted({*trigger.fields, *(ref.name for ref in refs if ref is not None and ref.root == "fields")}),
    )


# What a rule editor reads of a question's config: what an answer can be. The
# rest stays with the form, such as the rules on it (required_if, validation)
_CONFIG_KEYS = {
    "rows", "columns", "multiple", "allow_other", "allow_na", "min", "max", "step", "levels", "top_n", "unit",
    "currency", "decimals", "include_year", "include_time", "mode", "source",
}


def _config(field: VersionField) -> Optional[dict[str, Any]]:
    """Those keys only, checked against the type's schema, so nothing written
    under one by hand or by an older version gets out. None when they don't fit."""
    stored = field.config if isinstance(field.config, dict) else {}
    # list_id: a list picker isn't valid without it, and it isn't sent
    kept = {k: v for k, v in stored.items() if k in _CONFIG_KEYS or k == "list_id"}
    parsed = read_config(field.type, kept)
    return parsed.model_dump(include=_CONFIG_KEYS, exclude_none=True) or None if parsed is not None else None


def _question(field: VersionField) -> QuestionRead:
    """Written out key by key: a new key of a question is not shown until
    somebody adds it here."""
    return QuestionRead(
        key=field.key, question=field.question, type=field.type,
        # on other types they are settings, such as an upload's limits
        options=field.options if field.type in CHOICE_TYPES else None,
        config=_config(field),
    )


def get_form_fields(db: Session, form_id: int, employee: EmployeePrincipal) -> FormFieldsRead:
    """What rules may read of a form: the questions and hidden fields that the
    check before publishing knows (checks.check). For who may read every form."""
    if not form_access.can_read_all_forms(employee):
        raise AppError(403, "auth.permissions_any", needed="forms:read")
    form = forms_repository.published_snapshots(db, [form_id], employee.organisation_id).get(form_id)
    if form is None:
        raise AppError(404, "forms.not_found")
    asked = logic.ordered_fields(PublishedForm(form, form))  # the row has its version's snapshot
    return FormFieldsRead(
        form_id=form.id, name=form.name,
        questions=[_question(f) for f in asked if f.type not in DISPLAY_TYPES and f.key],
        hidden_fields=[HiddenFieldRead(key=h.key, label=h.label) for h in behaviour.settings_of(form).hidden_fields],
    )


# --- the document ----------------------------------------------------------------


@lru_cache(maxsize=1)
def _schema() -> dict[str, Any]:
    return WorkflowDocument.model_json_schema()


def _shape(schema: dict[str, Any]) -> dict[str, Any]:
    """A schema without what is around it: a $ref, or "or null"."""
    while True:
        if "$ref" in schema:
            schema = _schema()["$defs"][schema["$ref"].rsplit("/", 1)[-1]]
        elif "anyOf" in schema:
            schema = next(s for s in schema["anyOf"] if s.get("type") != "null")
        else:
            return schema


def _field_path(loc: tuple) -> list:
    """Where an error is in the document as it was sent. Pydantic adds the
    chosen type of a node or a person ("approval", "role") after its index;
    only the schema tells that from a field with the same name."""
    path: list = []
    schema = _shape(_schema())
    for piece in loc:
        chosen = schema.get("discriminator", {}).get("mapping", {}).get(piece)
        if chosen is not None:
            schema = _shape({"$ref": chosen})
            continue
        path.append(piece)
        inner = schema.get("items") if isinstance(piece, int) else schema.get("properties", {}).get(piece)
        # {}: a field that isn't in the schema, or a part without fields
        schema = _shape(inner or {})
    return path


def _invalid(exc: ValidationError, locale: str) -> RequestValidationError:
    problems = []
    for error in exc.errors(include_url=False, include_input=False):
        code = f"workflows.{error['type']}"
        # the document's own errors aren't in the shared validation catalogue;
        # English keeps Pydantic's wording, like every other 422
        if locale != "en" and code in i18n.codes():
            error["msg"] = i18n.t(code, locale, **error.get("ctx", {}))
        problems.append({**error, "loc": ("body", "document", *_field_path(error["loc"]))})
    return RequestValidationError(problems)


def _ensure_fits(document: dict[str, Any]) -> None:
    # surrogatepass: bad text is refused by the document itself, with its reason
    size = len(json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "surrogatepass"))
    if size > MAX_DOCUMENT_KB * 1024:
        raise AppError(413, "workflows.document_too_large", limit_kb=MAX_DOCUMENT_KB)


def _document(raw: dict[str, Any], locale: str) -> dict[str, Any]:
    """The document as it is stored. Measured again with its defaults filled
    in, so what the API returns can always be sent back."""
    try:
        _ensure_fits(raw)
        document = WorkflowDocument.model_validate(raw).to_json()
        _ensure_fits(document)
        return document
    except ValidationError as exc:
        raise _invalid(exc, locale) from None
    except RecursionError:
        raise AppError(422, "workflows.document_too_deep") from None


# --- changing --------------------------------------------------------------------


def _lock(db: Session, workflow_id: int, employee: EmployeePrincipal) -> Workflow:
    """The workflow, held until the commit: locked before it is loaded, so
    what it's compared with is what the last save left."""
    repository.lock_workflow(db, workflow_id, employee.organisation_id)
    return _get(db, workflow_id, employee)


def _ensure_draft_unchanged(row: Workflow, if_match: Optional[str]) -> None:
    wanted = wanted_by(if_match)
    if wanted is None:
        raise AppError(status.HTTP_428_PRECONDITION_REQUIRED, "workflows.if_match_required")
    if wanted != draft_etag(row):
        raise AppError(409, "workflows.draft_changed")


def _commit(db: Session, row: Workflow) -> WorkflowRead:
    """Saves and reads back while the lock is still held: after the commit
    the draft_etag could already be somebody else's newer draft."""
    db.flush()
    db.refresh(row)
    saved = _read(row)
    db.commit()
    return saved


def _log_data(row: Workflow, **more: Any) -> dict[str, Any]:
    return {"title": row.name, "nodes": len(row.draft["nodes"]), **more}


def create_workflow(db: Session, payload: WorkflowCreate, employee: EmployeePrincipal, locale: str) -> WorkflowRead:
    document = _document(payload.document, locale) if payload.document is not None else WorkflowDocument().to_json()
    row = repository.add_workflow(db, Workflow(
        organisation_id=employee.organisation_id, name=payload.name, description=payload.description or None,
        status="draft", draft=document, created_by=employee.id,
    ))
    audit.record_created(db, row, data=_log_data(row))
    return _commit(db, row)


def update_workflow(
    db: Session, workflow_id: int, payload: WorkflowUpdate, employee: EmployeePrincipal, *,
    if_match: Optional[str], locale: str,
) -> WorkflowRead:
    row = _lock(db, workflow_id, employee)
    _ensure_draft_unchanged(row, if_match)
    sent = payload.model_fields_set
    document = _document(payload.document, locale) if "document" in sent else row.draft
    before = audit.snapshot(row)
    if "name" in sent:
        row.name = payload.name
    if "description" in sent:
        row.description = payload.description or None
    redrawn = not _same(document, row.draft)
    if redrawn:
        row.draft = document
        # SQLAlchemy compares with ==, and would skip a rule's 1 made true
        flag_modified(row, "draft")
    data = _log_data(row, document_changed=redrawn)
    if audit.record_changes(db, row, before, data=data) is None and redrawn:
        audit.record(db, "workflow.updated", entity=row, data=data)
    return _commit(db, row)


# --- publishing ------------------------------------------------------------------


def _issues(
    db: Session, row: Workflow, locale: str, document: Optional[WorkflowDocument] = None, *,
    publisher: Optional[EmployeePrincipal] = None,
    shared: Optional[checks.Shared] = None,
) -> list[IssueRead]:
    """Of the draft, or of another `document` of the workflow's. `publisher`:
    whose access to data tables counts, None when it runs already."""
    if document is None:
        document = WorkflowDocument.model_validate(row.draft)
    found = checks.check(db, document, organisation_id=row.organisation_id, workflow_id=row.id, publisher=publisher, shared=shared)
    return [
        IssueRead(
            code=i.code, node_id=i.node_id, edge_id=i.edge_id, field=i.field, message=i18n.t(i.code, locale, **i.params)
        )
        for i in found
    ]


def check_workflow(db: Session, workflow_id: int, employee: EmployeePrincipal, locale: str) -> list[IssueRead]:
    """What the saved draft still needs before it can be published."""
    return _issues(db, _get(db, workflow_id, employee), locale, publisher=employee)


def simulate_workflow(
    db: Session, workflow_id: int, payload: SimulationRequest, employee: EmployeePrincipal, locale: str
) -> SimulationRead:
    """Where a response would go by the draft, or by `document` in its place.
    Changes nothing (simulator.py)."""
    row = _get(db, workflow_id, employee)
    document = _document(payload.document, locale) if payload.document is not None else row.draft
    return simulator.simulate(db, WorkflowDocument.model_validate(document), payload, employee, locale)


def affected_by_form(db: Session, form_id: int, employee: EmployeePrincipal, locale: str) -> AffectedRead:
    """After a form is published: the live workflows that use it and whose
    running version now has something to fix, and the dashboards with a chart
    that can't be drawn any more."""
    organisation_id = employee.organisation_id
    if not forms_repository.names_in_organisation(db, [form_id], organisation_id):
        raise AppError(404, "forms.not_found")
    workflows = []
    live = [
        (row, WorkflowDocument.model_validate(version.document))
        for row, version in repository.live_versions(db, organisation_id)
    ]
    shared = checks.Shared(live={row.id: document for row, document in live})
    for row, document in live:
        if form_id not in checks.ids_used(document).get("form", ()):
            continue
        issues = _issues(db, row, locale, document, shared=shared)
        of_table = {n.id: n.config.run.table_id for n in document.nodes if n.id in checks._table_nodes(document)}
        unseen = set(of_table.values()) - _table_names(db, set(of_table.values()) - {None}, employee).keys()
        # nothing of a table the caller can't read, not even that something is wrong with it
        issues = [
            i for i in issues
            if not ((i.field or "").startswith("config.run.") and i.node_id in of_table and of_table[i.node_id] in unseen)
        ]
        if issues:
            workflows.append(AffectedWorkflow(id=row.id, name=row.name, issues=issues))
    dashboards = dashboards_service.broken_by_form(db, form_id, employee)
    return AffectedRead(workflows=workflows, dashboards=[AffectedDashboard(id=i, name=name) for i, name in dashboards])


def _hold_tables(db: Session, row: Workflow) -> None:
    """Until it is published, so that whoever changes one of them after the
    checks is told that this workflow uses it."""
    for table_id in sorted(checks.ids_used(WorkflowDocument.model_validate(row.draft)).get("table", ())):
        data_tables_repository.lock_table(db, table_id, row.organisation_id, shared=True)


def publish_workflow(
    db: Session, workflow_id: int, employee: EmployeePrincipal, *, if_match: Optional[str], locale: str
) -> WorkflowRead:
    row = _lock(db, workflow_id, employee)
    _ensure_draft_unchanged(row, if_match)
    changed = has_unpublished_changes(row)
    if not changed and row.status == "live":
        raise AppError(409, "workflows.nothing_to_publish")
    # a retired one is checked again too: its form may be gone by now
    _hold_tables(db, row)
    issues = _issues(db, row, locale, publisher=employee)
    if issues:
        raise CodedHTTPException(
            422, detail=[i.model_dump() for i in issues], code="workflows.not_publishable"
        )
    version: Optional[WorkflowVersion] = row.current_version
    if changed:
        version = repository.add_version(db, row, document=row.draft, published_by=employee.id)
    row.status = "live"
    audit.record(db, "workflow.published", entity=row, data=_log_data(row, version=version.number))
    return _commit(db, row)


def retire_workflow(db: Session, workflow_id: int, employee: EmployeePrincipal) -> WorkflowRead:
    """No new instances. What runs stays on its version, so none is deleted."""
    row = _lock(db, workflow_id, employee)
    if row.status != "live":
        raise AppError(409, "workflows.not_live")
    row.status = "retired"
    audit.record(db, "workflow.retired", entity=row, data=_log_data(row, version=row.current_version.number))
    return _commit(db, row)
