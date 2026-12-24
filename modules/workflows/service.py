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

from . import checks, repository
from .document import WorkflowDocument
from .dto import IssueRead, VersionRead, VersionSummary, WorkflowCreate, WorkflowRead, WorkflowSummary, WorkflowUpdate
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


def list_versions(db: Session, workflow_id: int, employee: EmployeePrincipal) -> list[VersionSummary]:
    row = _get(db, workflow_id, employee)
    versions = repository.list_versions(db, row.id, employee.organisation_id)
    return [VersionSummary.model_validate(v) for v in versions]


def get_version(db: Session, workflow_id: int, number: int, employee: EmployeePrincipal) -> VersionRead:
    row = _get(db, workflow_id, employee)
    version = repository.get_version(db, row.id, number, employee.organisation_id)
    if version is None:
        raise AppError(404, "workflows.version_not_found")
    return VersionRead.model_validate(version)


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


def _issues(db: Session, row: Workflow, locale: str) -> list[IssueRead]:
    found = checks.check(
        db, WorkflowDocument.model_validate(row.draft), organisation_id=row.organisation_id, workflow_id=row.id
    )
    return [
        IssueRead(
            code=i.code, node_id=i.node_id, edge_id=i.edge_id, field=i.field, message=i18n.t(i.code, locale, **i.params)
        )
        for i in found
    ]


def check_workflow(db: Session, workflow_id: int, employee: EmployeePrincipal, locale: str) -> list[IssueRead]:
    """What the saved draft still needs before it can be published."""
    return _issues(db, _get(db, workflow_id, employee), locale)


def publish_workflow(
    db: Session, workflow_id: int, employee: EmployeePrincipal, *, if_match: Optional[str], locale: str
) -> WorkflowRead:
    row = _lock(db, workflow_id, employee)
    _ensure_draft_unchanged(row, if_match)
    changed = has_unpublished_changes(row)
    if not changed and row.status == "live":
        raise AppError(409, "workflows.nothing_to_publish")
    # a retired one is checked again too: its form may be gone by now
    issues = _issues(db, row, locale)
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
