import copy
import secrets
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from common.errors import AppError, CodedHTTPException
from common.fingerprint import fingerprint, wanted_by
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.events import service as events
from modules.units import repository as units_repository

from . import access, logic, repository
from .dto import (
    LEGACY_SETTING_KEYS,
    media_ids_in_config,
    media_ids_in_theme,
    FormCreate,
    FormFieldCreate,
    FormSettings,
    LookupConfig,
    branch_id_of,
    LookupOption,
    read_config,
    FormSettingsPatch,
    FormSettingsRead,
    FormUpdate,
    FormVersionDiff,
    DiffItem,
    PrefillLinkCreate,
    PrefillLinkRead,
    FormRegradeRead,
    stored_settings,
    stored_scoring,
    validate_question_scoring,
    is_scored,
    CHOICE_TYPES,
    DiffPart,
)
from .model import SNAPSHOT_FIELD_ATTRS, Form, FormVersion, PublishedForm, VersionField, new_field_key


def _new_public_token() -> str:
    return secrets.token_urlsafe(16)


def _should_have_public_token(form_or_data) -> bool:
    """Public token applies to questionnaires that accept customers."""
    type_ = getattr(form_or_data, "type", None) or (
        form_or_data.get("type") if isinstance(form_or_data, dict) else None
    )
    submitter = getattr(form_or_data, "submitter_type", None) or (
        form_or_data.get("submitter_type") if isinstance(form_or_data, dict) else None
    )
    return type_ == "questionnaire" and "customer" in (submitter or [])


def _ensure_creator(form: Form, employee_id: int) -> None:
    if form.created_by != employee_id:
        raise AppError(403, "forms.creator_only")


def _ensure_creator_can_delete(form: Form, employee_id: int) -> None:
    _ensure_creator(form, employee_id)
    if form.is_active:
        raise AppError(409, "forms.must_be_inactive")


def ordered_sections(sections: list[dict]) -> list[dict]:
    """Canonical section order, shared by the logic checks and the
    respondent's path (forms/logic.py) so both agree on what "forward" means."""
    return logic.ordered_sections(sections)


def branch_key(field_type: str, value: Any) -> str:
    """Normalise an answer (or a branching key) so they compare the same way
    _correctness_fraction compares answers."""
    key = str(value).strip()
    return key.lower() if field_type == "boolean" else key


def _ensure_known_field_ids(form: Form, payload: FormUpdate) -> None:
    if payload.fields is None:
        return
    ids = [f.id for f in payload.fields if f.id is not None]
    if len(ids) != len(set(ids)):
        raise AppError(422, "forms.duplicate_fields")
    own_ids = {f.id for f in form.fields}
    foreign = [i for i in ids if i not in own_ids]
    if foreign:
        raise AppError(422, "forms.foreign_fields", foreign=foreign)


def validate_branching(
    form_type: str, sections: Optional[list[dict]], fields: list[dict]
) -> None:
    """Public because the AI form generator runs it too, so a draft it returns
    is one create_form accepts.

    Branching rules must target a later section (or "end"), so a path can
    never loop. Only forms with sections can branch (exams too, T2.10.23)."""
    sections = sections or []
    has_rules = any(f.get("branching") for f in fields) or any(
        s.get("next_section_id") is not None for s in sections
    )
    if not has_rules:
        return

    def fail(code: str, **params):
        raise AppError(422, code, **params)

    if not sections:
        fail("forms.branching_needs_sections")

    position = {s["id"]: i for i, s in enumerate(ordered_sections(sections))}
    if len(position) != len(sections):
        fail("forms.duplicate_section_ids")

    def check_target(source_id: int, target) -> None:
        if target == "end":
            return
        if target not in position:
            fail("forms.branching_unknown_target", target=target)
        if position[target] <= position[source_id]:
            fail("forms.branching_backwards", source=source_id, target=target)

    branching_sections: set[int] = set()
    for f in fields:
        if not f.get("branching"):
            continue
        sid = f.get("section_id")
        if sid not in position:
            fail("forms.branching_outside_section")
        if sid in branching_sections:
            fail("forms.branching_one_per_section", section=sid)
        branching_sections.add(sid)
        for target in f["branching"].values():
            check_target(sid, target)

    for s in sections:
        if s.get("next_section_id") is not None:
            check_target(s["id"], s["next_section_id"])


def _hidden_keys(settings: Optional[dict]) -> set[str]:
    """The hidden fields (T2.2.7) a form's settings declare."""
    return {
        h["key"] for h in (settings or {}).get("hidden_fields") or []
        if isinstance(h, dict) and isinstance(h.get("key"), str)
    }


def _logic_row(f) -> dict:
    """What the logic checks need of a saved field."""
    return {
        "id": f.id, "key": f.key, "question": f.question, "type": f.type, "order": f.order,
        "section_id": f.section_id, "visible_if": f.visible_if, "config": f.config,
    }


class _Row:
    """A field row read like a field, for logic.legacy_routes."""

    def __init__(self, row: dict):
        self.id = row.get("id") or 0
        self.key = row.get("key")
        self.type = row.get("type")
        self.order = row.get("order") or 0
        self.section_id = row.get("section_id")
        self.branching = row.get("branching")


def _apply_logic(
    form_type: str, sections: Optional[list[dict]], fields: list[dict], *, existing, settings: Optional[dict],
) -> Optional[list[dict]]:
    """Gets field rows and sections ready to save with their logic (E2.3):
    every question gets its key (a question whose type changes gets a new
    one, and rules follow it), old branching becomes its section's routes,
    and the rules are checked. Returns the sections to save; the rows are
    changed in place."""
    by_id = {f.id: f for f in existing}
    taken = {f.key for f in existing}
    renamed: dict[str, str] = {}
    for row in fields:
        old = by_id.get(row.get("id"))
        if old is not None:
            # sent without a rule: it keeps the one it has
            row.setdefault("visible_if", copy.deepcopy(old.visible_if))
            key = old.key
            if row.get("type", old.type) != old.type:
                renamed[key] = key = new_field_key()
            row["key"] = key
        elif row.get("key"):
            # a new question can't take a key another one has (or just had)
            if row["key"] in taken:
                raise AppError(422, "forms.field_key_taken", key=row["key"])
            # nor one a question earlier in the same save brought
            taken.add(row["key"])
        else:
            row["key"] = new_field_key()
    sections = copy.deepcopy(sections) if sections else sections
    if renamed:
        for row in fields:
            row["visible_if"] = logic.rewrite_keys(row.get("visible_if"), renamed)
            if isinstance(row.get("config"), dict) and row["config"].get("required_if") is not None:
                row["config"] = {**row["config"], "required_if": logic.rewrite_keys(row["config"]["required_if"], renamed)}
        for s in sections or []:
            for route in s.get("routes") or []:
                route["when"] = logic.rewrite_keys(route.get("when"), renamed)
    rows = [_Row(r) for r in fields]
    for s in sections or []:
        if s.get("routes") is None:
            legacy = logic.legacy_routes(s["id"], rows)
            if legacy:
                s["routes"] = legacy
    for row in fields:
        row["branching"] = None
    _check_city_pickers(sections, fields)
    # a question sent without a config keeps the one it has, rule included
    checked = [
        row if "config" in row or by_id.get(row.get("id")) is None
        else {**row, "config": by_id[row["id"]].config}
        for row in fields
    ]
    logic.validate_logic(form_type, sections, checked, _hidden_keys(settings))
    return sections


def _check_city_pickers(sections: Optional[list[dict]], fields: list[dict]) -> None:
    """A city picker that follows a country question (country_key) names a
    country picker before it: one that points nowhere would leave the city
    waiting for a country that is never asked."""
    position = {s["id"]: i for i, s in enumerate(ordered_sections(sections or []))}
    ranked = sorted(
        enumerate(fields),
        key=lambda p: (position.get(p[1].get("section_id"), -1) if sections else 0, p[1].get("order") or 0, p[0]),
    )
    countries: set[str] = set()
    for _, row in ranked:
        if row.get("type") != "lookup":
            continue
        config = row.get("config") or {}
        if config.get("source", "country") == "country" and row.get("key"):
            countries.add(row["key"])
        elif config.get("source") == "city" and config.get("country_key") and config["country_key"] not in countries:
            raise AppError(422, "forms.lookup_country_key", question=row.get("question") or "")


def has_submissions(db: Session, form: Form) -> bool:
    return repository.form_has_submissions(db, form.id)


def _ensure_same_org(form: Form, organisation_id: int) -> None:
    if form.organisation_id != organisation_id:
        raise AppError(404, "forms.not_found")


def get_form_for_employee(db: Session, form_id: int, employee: EmployeePrincipal) -> Form:
    """The form as the editor and reviewers read it. Respondents get theirs
    through their in-progress submission instead (without the answers)."""
    form = get_form(db, form_id, organisation_id=employee.organisation_id)
    if not access.can_read_form(employee, form):
        raise AppError(403, "forms.view_denied")
    return form


def get_form(db: Session, form_id: int, *, organisation_id: Optional[int] = None) -> Form:
    form = repository.get_form(db, form_id)
    if form is None:
        raise AppError(404, "forms.not_found")
    if organisation_id is not None:
        _ensure_same_org(form, organisation_id)
    return form


def list_forms(
    db: Session,
    *,
    employee: EmployeePrincipal,
    is_active: Optional[bool],
    is_archived: Optional[bool],
    submitter_type: Optional[str],
    created_by: Optional[int],
    name: Optional[str],
    form_type: Optional[str],
    limit: int,
    offset: int,
) -> tuple[list[Form], int]:
    organisation_id = employee.organisation_id
    if not access.can_read_all_forms(employee):
        # Without a form permission the only forms you can open are your own,
        # so those are all that's listed; asking for someone else's is empty.
        # Forms to answer come from /forms/assigned-to-me instead.
        if created_by not in (None, employee.id):
            return [], 0
        created_by = employee.id
    items = repository.list_forms(
        db,
        organisation_id=organisation_id,
        is_active=is_active,
        is_archived=is_archived,
        submitter_type=submitter_type,
        created_by=created_by,
        name=name,
        form_type=form_type,
        limit=limit,
        offset=offset,
    )
    total = repository.count_forms(
        db,
        organisation_id=organisation_id,
        is_active=is_active,
        is_archived=is_archived,
        submitter_type=submitter_type,
        created_by=created_by,
        name=name,
        form_type=form_type,
    )
    return items, total


def _ensure_units_in_organisation(db: Session, unit_ids, organisation_id: int) -> None:
    """A form can only be targeted at units of its own organisation."""
    wanted = list(dict.fromkeys(unit_ids or []))
    found = units_repository.unit_ids_in_organisation(db, wanted, organisation_id)
    for unit_id in wanted:  # the first missing one, in the order sent
        if unit_id not in found:
            raise AppError(404, "units.id_not_found", unit_id=unit_id)


def _ensure_lookup_lists_in_organisation(db: Session, fields: Optional[list[dict]], organisation_id: int) -> None:
    """A list picker can only use one of its organisation's answer lists:
    another organisation's list reads as missing, like a deleted one."""
    from modules.lookup_lists import repository as lookup_lists_repository

    wanted = list(dict.fromkeys(
        (f.get("config") or {}).get("list_id") for f in fields or []
        if f.get("type") == "lookup" and (f.get("config") or {}).get("list_id") is not None
    ))
    found = lookup_lists_repository.ids_in_organisation(db, wanted, organisation_id)
    for list_id in wanted:  # the first missing one, in the order sent
        if list_id not in found:
            raise AppError(404, "lookup_lists.id_not_found", list_id=list_id)


# --- versions (E1.5) ----------------------------------------------------------
# The form row's fields and sections are the draft. Publishing freezes them
# into a FormVersion; respondents, scoring and submission views use the
# version a submission was started on. Name, description, settings, audience
# and status stay live on the form. The type can't change once published.


def snapshot_of(form: Form) -> dict:
    """The draft's structure, as a version stores it."""
    return {
        "type": form.type,
        "sections": copy.deepcopy(form.sections),
        "scoring": copy.deepcopy(form.scoring) or None,
        "fields": [
            {attr: copy.deepcopy(getattr(f, attr)) for attr in SNAPSHOT_FIELD_ATTRS}
            for f in sorted(form.fields, key=lambda f: (f.order, f.id or 0))
        ],
    }


_SECTION_DEFAULTS = {
    "title": None, "description": None, "order": 0, "score_weight": 1.0, "next_section_id": None,
    "routes": None,
}


def _section(s: dict) -> dict:
    """A section with its defaults filled in, so one stored before a key
    existed compares equal to the same section saved again."""
    return {"id": s["id"], **{k: s.get(k, d) for k, d in _SECTION_DEFAULTS.items()}}


def _comparable(snapshot: dict) -> dict:
    """A snapshot without what doesn't change what respondents get: field
    ids (a question restored from an old version gets a new id), and old
    branching, read as the routes it means (E2.3)."""
    fields = [VersionField.from_snapshot(f) for f in snapshot.get("fields") or []]
    sections = [
        {**_section(s), "routes": logic.section_routes(s, fields) or None}
        for s in snapshot.get("sections") or []
    ]
    return {
        "type": snapshot.get("type"),
        "sections": sorted(sections, key=lambda s: s["id"]),
        "scoring": snapshot.get("scoring") or None,
        "fields": sorted(
            (
                {**{k: v for k, v in f.items() if k not in ("id", "branching")}, "scoring": f.get("scoring") or None,
                 "tags": f.get("tags") or None}
                for f in snapshot.get("fields") or []
            ),
            key=lambda f: f.get("key") or "",
        ),
    }


# --- picker questions (T2.10.10) -------------------------------------------------

LOOKUP_LIMIT = 50


def _lookup_field(view, field_id: int):
    field = next((f for f in view.fields if f.id == field_id and f.type == "lookup"), None)
    if field is None:
        raise AppError(404, "forms.lookup_not_found")
    return field


def lookup_options(
    db: Session, view, field_id: int, *, search: str = "", country: Optional[str] = None, locale: str = "en",
    codes: Optional[list[str]] = None,
) -> list[LookupOption]:
    """What a picker question of `view` offers; see field_lookup_options."""
    return field_lookup_options(
        db, _lookup_field(view, field_id), view.organisation_id,
        search=search, country=country, locale=locale, codes=codes,
    )


def field_lookup_options(
    db: Session, field, organisation_id: int, *, search: str = "", country: Optional[str] = None,
    locale: str = "en", codes: Optional[list[str]] = None,
) -> list[LookupOption]:
    """What a picker question offers, matching `search`, in the reader's
    language. Branches (active ones) and answer lists are the form's own
    organisation's only. `country`: the country an earlier question picked,
    for a city picker that follows one. `codes`: instead of searching, the
    labels of these codes (an answer already given), the ones that still
    exist."""
    from common.services import places
    from modules.lookup_lists import service as lookup_lists
    from modules.units import repository as units_repository

    if getattr(field, "type", None) != "lookup":
        raise AppError(404, "forms.lookup_not_found")
    config = read_config("lookup", field.config) or LookupConfig()
    wanted = search.strip().casefold()
    asked = list(dict.fromkeys(c for c in (codes or []) if c))[:LOOKUP_LIMIT] if codes is not None else None
    if config.source in ("country", "city"):
        if asked is not None:
            labelled = ((c, places.label(config.source, c, locale)) for c in asked)
            return [LookupOption(code=c, label=n) for c, n in labelled if n]
        place_country = config.country or (country if country and len(country) == 2 and country.isalpha() else None)
        rows = places.search(config.source, search, country=place_country.upper() if place_country else None,
                             locale=locale, limit=LOOKUP_LIMIT)
        return [LookupOption(code=c, label=n) for c, n in rows]
    if config.source == "branch":
        ids = None
        if asked is not None:
            ids = [i for i in (branch_id_of(c) for c in asked) if i is not None]
            if not ids:
                return []
        units = units_repository.active_branches(
            db, organisation_id=organisation_id, search=search.strip(), ids=ids, limit=LOOKUP_LIMIT,
        )
        return [LookupOption(code=str(u.id), label=u.name) for u in units]
    items = lookup_lists.items_of(db, config.list_id, organisation_id)
    if asked is not None:
        chosen = set(asked)
        return [LookupOption(code=i["code"], label=i.get(locale) or i["en"]) for i in items if i["code"] in chosen]
    found = [
        LookupOption(code=i["code"], label=i.get(locale) or i["en"])
        for i in items
        if not wanted or any(wanted in str(i.get(k) or "").casefold() for k in ("code", "en", "ar"))
    ]
    return found[:LOOKUP_LIMIT]


def lookup_labeller(db: Session, organisation_id: int, locale: str = "en"):
    """(field, code) -> the label a picker answer shows, in `locale`; the code
    itself when it is gone (a branch removed, a list item renamed)."""
    from common.services import places
    from modules.lookup_lists import service as lookup_lists
    from modules.units import repository as units_repository

    lists: dict[Optional[int], dict[str, dict]] = {}
    units: dict[int, Optional[str]] = {}

    def label(field, code: Any) -> Any:
        if not isinstance(code, str) or not code:
            return code
        config = read_config("lookup", getattr(field, "config", None))
        source = config.source if config is not None else "country"
        if source in ("country", "city"):
            return places.label(source, code, locale) or code
        if source == "branch":
            unit_id = branch_id_of(code)
            if unit_id is None:
                return code
            if unit_id not in units:
                unit = units_repository.get_unit(db, unit_id)
                units[unit_id] = unit.name if unit is not None and unit.organisation_id == organisation_id else None
            return units[unit_id] or code
        list_id = config.list_id if config is not None else None
        if list_id not in lists:
            lists[list_id] = {i["code"]: i for i in lookup_lists.items_of(db, list_id, organisation_id)}
        item = lists[list_id].get(code)
        return (item.get(locale) or item.get("en")) if item else code

    return label


def draft_etag(form: Form) -> str:
    """A short fingerprint of everything the builder edits (T2.10.11): a
    save sent with an older one was made over a newer draft, e.g. from
    another tab, and is refused instead of overwriting it."""
    return fingerprint({
        **snapshot_of(form),
        "name": form.name,
        "description": form.description,
        "submitter_type": list(form.submitter_type or []),
        "assigned_to_units": list(form.assigned_to_units or []),
        "settings": form.settings,
    })


def ensure_draft_unchanged(form: Form, if_match: Optional[str]) -> None:
    """409 when the save was made over another draft than the one stored."""
    wanted = wanted_by(if_match)
    if wanted is not None and wanted != draft_etag(form):
        raise AppError(409, "forms.draft_changed")


def has_unpublished_changes(form: Form) -> bool:
    version = form.current_version
    if version is None:
        return True
    return _comparable(snapshot_of(form)) != _comparable(version.snapshot or {})


def published(form: Form) -> Optional[PublishedForm]:
    """The form as respondents get it now, or None before its first publish."""
    if form.current_version is None:
        return None
    return PublishedForm(form, form.current_version)


def as_answered(submission) -> "Form | PublishedForm":
    """The form a submission is checked, scored and shown against: the version
    it was started on. Rows from before versions fall back to the current one."""
    if submission.form_version is not None:
        return PublishedForm(submission.form, submission.form_version)
    return published(submission.form) or submission.form


def find_published_field(db: Session, form: Form, field_id: int, *, include_draft: bool = True):
    """A question by id, as respondents may be answering it: the current
    version first, then older ones (an attempt started before a publish),
    then, with include_draft, the draft (the builder previewing a question's
    limits)."""
    view = published(form)
    for f in view.fields if view else []:
        if f.id == field_id:
            return f
    for version in repository.list_versions(db, form.id):
        if form.current_version_id == version.id:
            continue
        for f in (version.snapshot or {}).get("fields") or []:
            if f.get("id") == field_id:
                return VersionField.from_snapshot(f)
    if not include_draft:
        return None
    return next((f for f in form.fields if f.id == field_id), None)


_ANSWER_KEY_ATTRS = ("right_answer", "score_weight", "scoring")


def _key_value(field: dict, attr: str) -> Any:
    # versions from before E2.4 have no "scoring": the same as none set
    value = field.get(attr)
    return (value or None) if attr == "scoring" else value


def _answer_key_changes(old: Optional[dict], new: dict) -> tuple[dict, dict]:
    """What a publish changes in how answers are scored: correct answers,
    weights and points of questions that were already in the previous
    version (matched by key), section weights, and the form's scoring
    config. ({change-log entries}, {key: question})."""
    if not old:
        return {}, {}
    changes: dict[str, Any] = {}
    labels: dict[str, str] = {}
    if (old.get("scoring") or None) != (new.get("scoring") or None):
        changes["scoring"] = [audit.value(old.get("scoring")), audit.value(new.get("scoring"))]
    before = {f.get("key"): f for f in old.get("fields") or []}
    for f in new.get("fields") or []:
        prev = before.get(f.get("key"))
        if prev is None:
            continue
        for attr in _ANSWER_KEY_ATTRS:
            if _key_value(prev, attr) != _key_value(f, attr):
                changes[f"{f['key']}.{attr}"] = [audit.value(prev.get(attr)), audit.value(f.get(attr))]
                labels[f["key"]] = audit.value(f.get("question") or "")
    s_before = {s["id"]: s for s in old.get("sections") or []}
    for sec in new.get("sections") or []:
        prev = s_before.get(sec["id"])
        if prev is not None and prev.get("score_weight", 1.0) != sec.get("score_weight", 1.0):
            changes[f"section_{sec['id']}.score_weight"] = [
                prev.get("score_weight", 1.0), sec.get("score_weight", 1.0),
            ]
    return changes, labels


def _record_publish(db: Session, form: Form, previous: Optional[dict], version: FormVersion) -> None:
    questions, sections = _diff(previous, version.snapshot)
    audit.record(db, "form.published", entity=form, data={
        "version": version.number,
        "questions_added": len(questions.added),
        "questions_removed": len(questions.removed),
        "questions_changed": len(questions.changed),
        "sections_changed": len(sections.added) + len(sections.removed) + len(sections.changed),
    })
    changes, labels = _answer_key_changes(previous, version.snapshot)
    if changes:
        audit.record(db, "form.answer_key_changed", entity=form, changes=changes,
                     data={"version": version.number, "questions": labels})


def _publish(db: Session, form: Form, employee_id: Optional[int]) -> FormVersion:
    """New version from the draft, made current, with its event. No commit."""
    previous = form.current_version.snapshot if form.current_version is not None else None
    version = repository.add_version(db, form, snapshot=snapshot_of(form), published_by=employee_id)
    _record_publish(db, form, previous, version)
    events.emit(
        db,
        "form.published",
        aggregate_type="form",
        aggregate_id=form.id,
        organisation_id=form.organisation_id,
        payload={
            "form_id": form.id, "type": form.type, "public": bool(form.public_token),
            "version_id": version.id, "version": version.number,
        },
    )
    return version


def publish_form(db: Session, *, form_id: int, employee: EmployeePrincipal) -> Form:
    form = get_form(db, form_id, organisation_id=employee.organisation_id)
    if not access.can_manage_form(employee, form):
        raise AppError(403, "forms.publish_denied")
    if not has_unpublished_changes(form):
        raise CodedHTTPException(
            status.HTTP_409_CONFLICT, "The draft has no changes to publish", code="nothing_to_publish"
        )
    _publish(db, form, employee.id)
    db.commit()
    db.refresh(form)
    return form


def list_versions(db: Session, *, form_id: int, employee: EmployeePrincipal) -> list[dict]:
    form = get_form_for_employee(db, form_id, employee)
    counts = repository.count_submissions_by_version(db, form.id)
    return [
        {
            "id": v.id, "number": v.number, "published_at": v.published_at,
            "published_by": v.published_by,
            "question_count": len((v.snapshot or {}).get("fields") or []),
            "submission_count": counts.get(v.id, 0),
        }
        for v in repository.list_versions(db, form.id)
    ]


def get_version(
    db: Session, *, form_id: int, number: int, employee: EmployeePrincipal
) -> tuple[Form, FormVersion]:
    form = get_form_for_employee(db, form_id, employee)
    version = repository.get_version(db, form.id, number)
    if version is None:
        raise AppError(404, "forms.version_not_found")
    return form, version


_DIFF_QUESTION_ATTRS = tuple(a for a in SNAPSHOT_FIELD_ATTRS if a not in ("id", "key"))
def _section_changes(a: dict, b: dict) -> list[str]:
    return [k for k, d in _SECTION_DEFAULTS.items() if a.get(k, d) != b.get(k, d)]


def _diff(old: Optional[dict], new: dict) -> tuple[DiffPart, DiffPart]:
    """Questions are matched by key, sections by id. Only which attributes
    changed is listed; the values are in the versions themselves."""
    old = old or {}
    before = {f.get("key"): f for f in old.get("fields") or []}
    after = {f.get("key"): f for f in new.get("fields") or []}
    changed = []
    for k, f in after.items():
        if k in before:
            # versions from before T2.7.3 have no "tags": the same as none
            names = [a for a in _DIFF_QUESTION_ATTRS
                     if (before[k].get(a) or None if a == "tags" else before[k].get(a))
                     != (f.get(a) or None if a == "tags" else f.get(a))]
            if names:
                changed.append(DiffItem(ref=k, label=f["question"], changes=names))
    questions = DiffPart(
        added=[DiffItem(ref=k, label=f["question"]) for k, f in after.items() if k not in before],
        removed=[DiffItem(ref=k, label=f["question"]) for k, f in before.items() if k not in after],
        changed=changed,
    )
    s_before = {s["id"]: s for s in old.get("sections") or []}
    s_after = {s["id"]: s for s in new.get("sections") or []}
    s_changed = []
    for i, sec in s_after.items():
        if i in s_before:
            names = _section_changes(s_before[i], sec)
            if names:
                s_changed.append(DiffItem(ref=i, label=sec.get("title", ""), changes=names))
    sections = DiffPart(
        added=[DiffItem(ref=i, label=x.get("title", "")) for i, x in s_after.items() if i not in s_before],
        removed=[DiffItem(ref=i, label=x.get("title", "")) for i, x in s_before.items() if i not in s_after],
        changed=s_changed,
    )
    return questions, sections


def diff_version(
    db: Session, *, form_id: int, number: int, against: Optional[str], employee: EmployeePrincipal
) -> FormVersionDiff:
    """What version `number` changed from the one before it (or from
    version `against`), or, with against="draft", what the draft changes on
    top of it."""
    form, version = get_version(db, form_id=form_id, number=number, employee=employee)
    if against == "draft":
        draft = snapshot_of(form)
        questions, sections = _diff(version.snapshot, draft)
        return FormVersionDiff(
            from_number=number, to="draft", questions=questions, sections=sections,
            scoring_changed=_scoring_changed(version.snapshot, draft),
        )
    if against is not None:
        if not (against.isascii() and against.isdigit() and len(against) <= 9):
            raise AppError(422, "forms.bad_compare_target")
        base = repository.get_version(db, form.id, int(against))
        if base is None:
            raise AppError(404, "forms.version_not_found")
    else:
        base = repository.get_version(db, form.id, number - 1) if number > 1 else None
    questions, sections = _diff(base.snapshot if base else None, version.snapshot)
    return FormVersionDiff(
        from_number=base.number if base else None, to=number, questions=questions, sections=sections,
        scoring_changed=_scoring_changed(base.snapshot if base else None, version.snapshot),
    )


def _scoring_changed(old: Optional[dict], new: Optional[dict]) -> bool:
    return ((old or {}).get("scoring") or None) != ((new or {}).get("scoring") or None)


def restore_version(db: Session, *, form_id: int, number: int, employee: EmployeePrincipal) -> Form:
    """Replaces the draft's structure with a version's. Nothing changes for
    respondents until the draft is published."""
    form = get_form(db, form_id, organisation_id=employee.organisation_id)
    _ensure_creator(form, employee.id)
    version = repository.get_version(db, form.id, number)
    if version is None:
        raise AppError(404, "forms.version_not_found")
    snapshot = copy.deepcopy(version.snapshot or {})
    fields = [
        {k: v for k, v in f.items() if k in SNAPSHOT_FIELD_ATTRS}
        for f in snapshot.get("fields") or []
    ]
    for f in fields:
        # a version from before E2.4 has no points: the restored question has none
        f.setdefault("scoring", None)
        f.setdefault("tags", None)
    # saved by restore_draft's commit, or rolled back with it
    audit.record(db, "form.version_restored", entity=form, data={"version": number})
    return repository.restore_draft(
        db, form, sections=snapshot.get("sections"), fields=fields, scoring=snapshot.get("scoring"),
    )


# --- regrading (E2.4, T2.4.7) ---------------------------------------------------


def _with_current_key(old: dict, current: dict) -> tuple[dict, dict[str, str]]:
    """An older version's snapshot given the current version's answer key:
    correct answers, weights and points of the questions both have (matched
    by key, of the same type and, for choices, with the same options), the
    weights of the sections both have, and the form's scoring config. Returns
    it with {key: question} of the questions it changed."""
    snapshot = copy.deepcopy(old)
    now = {f.get("key"): f for f in current.get("fields") or [] if f.get("key")}
    changed: dict[str, str] = {}
    for f in snapshot.get("fields") or []:
        key = f.get("key")
        live = now.get(key)
        if live is None or live.get("type") != f.get("type"):
            continue
        if f.get("type") in CHOICE_TYPES and live.get("options") != f.get("options"):
            # different choices: the current correct answer may not be one of them
            continue
        for attr in _ANSWER_KEY_ATTRS:
            if _key_value(f, attr) != _key_value(live, attr):
                f[attr] = copy.deepcopy(live.get(attr))
                changed[key] = f.get("question")
    weights = {s["id"]: s.get("score_weight", 1.0) for s in current.get("sections") or []}
    for s in snapshot.get("sections") or []:
        if s["id"] in weights:
            s["score_weight"] = weights[s["id"]]
    snapshot["scoring"] = copy.deepcopy(current.get("scoring")) or None
    return snapshot, changed


def regrade_form(db: Session, *, form_id: int, employee: EmployeePrincipal) -> FormRegradeRead:
    """Fixes the answer key of every older version to the current one's and
    regrades every finished response in the worker (T2.4.7). Fix the key in
    the draft and publish it first. Scores kept from older rules (E1.6) stay
    as they are."""
    form = get_form(db, form_id, organisation_id=employee.organisation_id)
    if not access.can_manage_form(employee, form):
        raise AppError(403, "forms.regrade_denied")
    current = form.current_version
    if current is None:
        raise AppError(409, "forms.regrade_unpublished")
    snapshot = current.snapshot or {}
    if not is_scored(snapshot.get("type") or form.type, snapshot.get("scoring")):
        raise AppError(409, "forms.regrade_not_scored")

    updated: list[int] = []
    questions: dict[str, str] = {}
    for version in repository.list_versions(db, form.id):
        if version.id == current.id:
            continue
        fixed, changed = _with_current_key(version.snapshot or {}, snapshot)
        if fixed != (version.snapshot or {}):
            repository.set_version_snapshot(db, version, fixed)
            updated.append(version.number)
            questions.update(changed)
    audit.record(db, "form.regraded", entity=form, data={
        "version": current.number, "versions_fixed": sorted(updated), "questions": questions,
    })
    db.commit()
    # after the commit, so the job reads the fixed versions
    from common.worker.dispatch import dispatch

    dispatch("results.rebuild", form_id=form.id, update_score=True, keep_legacy=True)
    return FormRegradeRead(version=current.number, versions_fixed=sorted(updated), questions=sorted(questions))


# --- pictures (E2.1) -------------------------------------------------------------


def _media_ids(fields, settings: Optional[dict]) -> set[int]:
    """File ids of the pictures these fields (rows or objects) and settings name."""
    ids: set[int] = set()
    for f in fields or []:
        config = f.get("config") if isinstance(f, dict) else getattr(f, "config", None)
        ids |= media_ids_in_config(config)
    return ids | media_ids_in_theme((settings or {}).get("theme"))


def media_for(db: Session, form, *, with_theme: bool = True) -> dict[str, str]:
    """Links to the pictures a form (a Form, a PublishedForm or a version's
    fields) shows, by file id."""
    from modules.files import service as files

    ids = _media_ids(form.fields, {"theme": form.theme} if with_theme else None)
    return files.media_links(db, organisation_id=form.organisation_id, file_ids=ids)


def _use_media(db: Session, form: Form, ids: set[int]) -> None:
    from modules.files import service as files

    files.use_form_media(db, form_id=form.id, organisation_id=form.organisation_id, file_ids=ids)


def _remap_media(value: Any, copies: dict[int, int]) -> Any:
    """`value` with every picture reference pointing at its copy."""
    if isinstance(value, dict):
        out = {k: _remap_media(v, copies) for k, v in value.items()}
        if isinstance(out.get("file_id"), int) and out["file_id"] in copies:
            out["file_id"] = copies[out["file_id"]]
        return out
    if isinstance(value, list):
        return [_remap_media(v, copies) for v in value]
    return value


def _field_rows(fields: list[FormFieldCreate]) -> list[dict]:
    """Field payloads as repository rows. An existing field sent without
    `config`, `visible_if`, `scoring` or `tags` keeps its own, so a client that
    doesn't know about them can't wipe them."""
    rows = []
    for f in fields:
        row = f.model_dump()
        if f.id is not None:
            for kept in ("config", "visible_if", "scoring", "tags"):
                if kept not in f.model_fields_set:
                    row.pop(kept)
        rows.append(row)
    return rows


def _merged_settings(form: Form, patch: FormSettingsPatch) -> dict:
    current = FormSettingsRead.model_validate(form.settings or {}).model_dump()
    merged = {**current, **patch.model_dump(exclude_unset=True)}
    try:
        return stored_settings(FormSettings.model_validate(merged))
    except ValidationError as exc:
        raise AppError(422, "forms.invalid_settings", error=exc.errors()[0]['msg']) from None


def _ensure_may_be_anonymous(db: Session, form: Form, form_type: str, settings: Optional[dict]) -> None:
    """A form isn't made anonymous while a form step of a workflow ties its
    responses to others': the tasks and their times would still say who sent
    them. The caller holds the form (lock_form), and so does a step that makes
    such a tie (repository.hold_forms)."""
    from types import SimpleNamespace

    from modules.workflow_tasks import repository as tasks_repository
    from modules.workflows import table_repository

    from . import behaviour

    wanted = SimpleNamespace(id=form.id, type=form_type, settings=settings)
    if behaviour.is_anonymous(form) or not behaviour.is_anonymous(wanted):
        return
    if tasks_repository.is_tied_by_form_step(db, form.id, form.organisation_id):
        raise AppError(409, "forms.anonymous_after_form_step")
    if table_repository.is_form_in_tables(db, form.id, form.organisation_id):
        # a workflow wrote them into rows that say who it was about, and when
        raise AppError(409, "forms.anonymous_after_table_rows")


def _ensure_settings_people(db: Session, settings: dict, organisation_id: int) -> None:
    """Everyone a form notifies (T2.2.3) works in the form's organisation."""
    ids = ((settings or {}).get("notify") or {}).get("employee_ids") or []
    if not ids:
        return
    from modules.employees import repository as employees_repository

    known = employees_repository.ids_in_organisation(db, organisation_id=organisation_id, employee_ids=ids)
    missing = [i for i in ids if i not in known]
    if missing:
        raise AppError(422, "forms.notify_unknown_people", ids=", ".join(map(str, missing)))


def _ensure_settings_endings(db: Session, settings: dict, organisation_id: int, form_id: Optional[int] = None) -> None:
    """An ending's next form is another published, public form of this
    organisation (T2.11.6). Another organisation's form is as good as missing."""
    for ending in (settings or {}).get("endings") or []:
        target = ending.get("next_form_id")
        if target is None:
            continue
        if form_id is not None and target == form_id:
            raise AppError(422, "forms.ending_next_form_self")
        if repository.get_live_public_form(db, target, organisation_id) is None:
            raise AppError(422, "forms.ending_next_form_unknown", id=target)


def next_form_token(db: Session, form, ending) -> Optional[str]:
    """The public link of the form an ending sends on to, if it is still
    one of this organisation's published public forms; None otherwise."""
    target = getattr(ending, "next_form_id", None)
    if target is None or form is None:
        return None
    other = repository.get_live_public_form(db, target, form.organisation_id)
    return other.public_token if other is not None and other.id != form.id else None


def ending_read(db: Session, form, ending):
    """An ending as respondents get it (EndingRead), or None."""
    if ending is None:
        return None
    from modules.submissions.dto import EndingRead

    read = EndingRead.model_validate(ending)
    read.next_form_token = next_form_token(db, form, ending)
    return read


def create_form(db: Session, *, payload: FormCreate, employee: EmployeePrincipal) -> Form:
    _ensure_units_in_organisation(db, payload.assigned_to_units, employee.organisation_id)
    data = payload.model_dump(exclude={"fields", *LEGACY_SETTING_KEYS})
    data["settings"] = stored_settings(payload.settings)
    data["scoring"] = stored_scoring(payload.scoring, data.get("sections"))
    _ensure_settings_people(db, data["settings"], employee.organisation_id)
    _ensure_settings_endings(db, data["settings"], employee.organisation_id)
    data["organisation_id"] = employee.organisation_id
    if _should_have_public_token(payload):
        data["public_token"] = _new_public_token()
    fields = _field_rows(payload.fields)
    _ensure_lookup_lists_in_organisation(db, fields, employee.organisation_id)
    validate_branching(payload.type, data.get("sections"), fields)
    data["sections"] = _apply_logic(
        payload.type, data.get("sections"), fields, existing=[], settings=data["settings"],
    )
    # an active form is live from creation: version 1 is published with it
    publish = data.get("is_active", True)

    media = _media_ids(fields, data.get("settings"))

    def before_commit(form: Form) -> None:
        _use_media(db, form, media)
        audit.record_created(db, form)
        if publish:
            _publish(db, form, employee.id)

    return repository.create_form(
        db, data=data, fields=fields, created_by=employee.id, before_commit=before_commit,
    )


_COPIED_FORM_ATTRS = (
    "source_type",
    "type",
    "description",
    "submitter_type",
    "assigned_to_units",
    "settings",
    "sections",
    "scoring",
    "chart_choices",
)
_COPIED_FIELD_ATTRS = (
    "question",
    "type",
    "options",
    "right_answer",
    "order",
    "help_text",
    "is_required",
    "score_weight",
    "section_id",
    "branching",
    "visible_if",
    "config",
    "scoring",
    "tags",
    # rules name questions by key: the copy keeps them
    "key",
)


def duplicate_form(db: Session, *, form_id: int, employee: EmployeePrincipal) -> Form:
    """A fresh, unpublished copy of the draft, with no responses or versions."""
    form = get_form(db, form_id, organisation_id=employee.organisation_id)
    if not access.can_manage_form(employee, form):
        raise AppError(403, "forms.duplicate_denied")

    data = {key: copy.deepcopy(getattr(form, key)) for key in _COPIED_FORM_ATTRS}
    data["name"] = f"{form.name[:248]} (copy)"
    data["organisation_id"] = employee.organisation_id
    # the copy has no responses whose results could be revealed
    data["settings"] = {**(data["settings"] or {}), "results_revealed": False}
    # inactive so it can be edited before anyone responds
    data["is_active"] = False
    if _should_have_public_token(data):
        data["public_token"] = _new_public_token()
    fields = [
        {key: copy.deepcopy(getattr(f, key)) for key in _COPIED_FIELD_ATTRS}
        for f in form.fields
    ]
    # the copy gets its own pictures, so deleting either form keeps the other whole
    media = _media_ids(fields, data["settings"])
    if media:
        from modules.files import service as files

        copies = files.copy_form_media(
            db, organisation_id=employee.organisation_id, file_ids=media, owner_employee_id=employee.id,
        )
        fields = [{**f, "config": _remap_media(f["config"], copies)} for f in fields]
        data["settings"] = _remap_media(data["settings"], copies)
        media = set(copies.values())

    def before_commit(copied: Form) -> None:
        _use_media(db, copied, media)
        audit.record_created(db, copied, data={"copied_from": form.id})

    return repository.create_form(
        db, data=data, fields=fields, created_by=employee.id, before_commit=before_commit,
    )


def rotate_public_token(
    db: Session, *, form_id: int, employee: EmployeePrincipal
) -> Form:
    form = get_form(db, form_id, organisation_id=employee.organisation_id)
    if not access.can_manage_form(employee, form):
        raise AppError(403, "forms.manage_denied")
    if form.type != "questionnaire" or "customer" not in (form.submitter_type or []):
        raise AppError(409, "forms.public_link_unavailable")
    # the token itself is never logged: anyone holding it can answer
    audit.record(db, "form.public_link_rotated", entity=form)
    return repository.set_public_token(db, form, _new_public_token())


def revoke_public_token(
    db: Session, *, form_id: int, employee: EmployeePrincipal
) -> Form:
    form = get_form(db, form_id, organisation_id=employee.organisation_id)
    if not access.can_manage_form(employee, form):
        raise AppError(403, "forms.manage_denied")
    if form.public_token:
        audit.record(db, "form.public_link_revoked", entity=form)
    return repository.set_public_token(db, form, None)


def _check_kept_config_scoring(form: Form, rows: list[dict]) -> None:
    """An existing question sent with points but without its config keeps
    the config it has (_field_rows): its points are checked against that."""
    stored = {f.id: f for f in form.fields}
    for row in rows:
        field = stored.get(row.get("id"))
        if field is None or "config" in row or not row.get("scoring"):
            continue
        try:
            row["scoring"] = validate_question_scoring(row.get("type", field.type), field.config, row["scoring"])
        except ValueError as exc:
            raise AppError(422, "forms.invalid_scoring", error=str(exc)) from None


def update_form(
    db: Session, *, form_id: int, payload: FormUpdate, employee: EmployeePrincipal,
    if_match: Optional[str] = None,
) -> Form:
    """Edits the draft. Respondents keep the published version until the
    draft is published (or the form is activated), so responses lock nothing:
    their submissions stay tied to the version they answered. With
    `if_match`, only the draft it fingerprints is overwritten (T2.10.11)."""
    # two tabs saving at once take turns, so the second one's If-Match is
    # compared with the draft the first one saved
    repository.lock_form(db, form_id)
    form = get_form(db, form_id, organisation_id=employee.organisation_id)
    _ensure_creator(form, employee.id)
    ensure_draft_unchanged(form, if_match)
    _ensure_known_field_ids(form, payload)
    if payload.type is not None and payload.type != form.type and form.current_version_id is not None:
        raise CodedHTTPException(
            status.HTTP_409_CONFLICT,
            "A published form can't change its type; duplicate it instead",
            code="form_type_locked",
        )

    data = payload.model_dump(exclude_unset=True, exclude={"fields"})
    if "assigned_to_units" in data:
        _ensure_units_in_organisation(db, data["assigned_to_units"], employee.organisation_id)
    if payload.sections is not None:
        # exclude_unset is recursive; store sections with their defaults filled in
        data["sections"] = [s.model_dump() for s in payload.sections]
        # a section sent without `routes` keeps its own (E2.3)
        stored = {s["id"]: s for s in form.sections or []}
        for sent, row in zip(payload.sections, data["sections"]):
            if "routes" not in sent.model_fields_set and row["id"] in stored:
                row["routes"] = copy.deepcopy(stored[row["id"]].get("routes"))
    if "settings" in data:
        if payload.settings is None:
            raise AppError(422, "forms.settings_null")
        data["settings"] = _merged_settings(form, payload.settings)
        _ensure_settings_people(db, data["settings"], employee.organisation_id)
        _ensure_settings_endings(db, data["settings"], employee.organisation_id, form.id)
    fields = _field_rows(payload.fields) if payload.fields is not None else None
    _ensure_lookup_lists_in_organisation(db, fields, employee.organisation_id)
    form_type = data.get("type") or form.type
    sections = data["sections"] if "sections" in data else form.sections
    validate_branching(
        form_type,
        sections,
        fields
        if fields is not None
        else [{"section_id": f.section_id, "branching": f.branching} for f in form.fields],
    )
    if "scoring" in data:
        data["scoring"] = stored_scoring(payload.scoring, sections)
    if fields is not None:
        _check_kept_config_scoring(form, fields)
    settings = data["settings"] if "settings" in data else form.settings
    _ensure_may_be_anonymous(db, form, form_type, settings)
    if fields is not None:
        converted = _apply_logic(form_type, sections, fields, existing=form.fields, settings=settings)
        if converted != sections:
            data["sections"] = converted
    else:
        logic.validate_logic(form_type, sections, [_logic_row(f) for f in form.fields], _hidden_keys(settings))
    before = audit.snapshot(form)
    media = _media_ids(fields, data.get("settings"))

    def before_commit(f: Form) -> None:
        _use_media(db, f, media)
        # draft questions are logged when they are published, not on every save
        audit.record_changes(db, f, before)

    return repository.update_form(db, form, data=data, fields=fields, before_commit=before_commit)


def delete_form(db: Session, *, form_id: int, employee: EmployeePrincipal) -> None:
    form = get_form(db, form_id, organisation_id=employee.organisation_id)
    _ensure_creator_can_delete(form, employee.id)
    responses = CodedHTTPException(
        status.HTTP_409_CONFLICT,
        "This form has responses, so it can't be deleted. Archive it instead.",
        code="form_has_submissions",
    )
    if repository.form_has_submissions(db, form.id):
        raise responses
    from modules.files import service as files
    from modules.workflows import table_erasure, table_repository

    # those that go with it (repository.delete_form)
    table_erasure.erase(
        db, organisation_id=form.organisation_id,
        submission_ids=table_repository.submissions_in_tables(db, form.id, form.organisation_id),
    )
    # the files cleanup job removes their stored bytes; this is rolled back
    # with everything else if the delete fails
    files.delete_for_form(db, form.id)
    # rolled back with the delete if it fails
    audit.record_deleted(db, form)
    # drafts go with the form; a response submitted since the check above
    # still blocks the delete at the foreign key
    if not repository.delete_form(db, form):
        raise responses


def toggle_active(
    db: Session, *, form_id: int, active: bool, employee: EmployeePrincipal
) -> Form:
    form = get_form(db, form_id, organisation_id=employee.organisation_id)
    if not access.can_manage_form(employee, form):
        raise AppError(403, "forms.modify_denied")
    before = audit.snapshot(form)
    if active and has_unpublished_changes(form):
        # going live means going live with the draft
        _publish(db, form, employee.id)
    form.is_active = active
    audit.record_changes(db, form, before, action="form.activated" if active else "form.deactivated")
    db.commit()
    db.refresh(form)
    return form


def reveal_form_results(
    db: Session, *, form_id: int, employee: EmployeePrincipal
) -> Form:
    form = get_form(db, form_id, organisation_id=employee.organisation_id)
    if not access.can_review(employee, form):
        raise AppError(403, "forms.reveal_denied")
    if not form.results_revealed:
        audit.record(db, "form.results_revealed", entity=form)
    form.results_revealed = True
    db.commit()
    db.refresh(form)
    return form


def list_assigned_to_me(
    db: Session,
    *,
    employee: EmployeePrincipal,
    limit: int,
    offset: int,
    my_status: Optional[str] = None,
    name: Optional[str] = None,
    form_type: Optional[str] = None,
) -> tuple[list[dict], int]:
    """Return forms targeted to the caller's unit set, enriched with my_status."""
    from modules.submissions.model import Submission

    unit_ids: list[int] = list(employee.assigned_unit_ids or [])
    if employee.unit_id is not None and employee.unit_id not in unit_ids:
        unit_ids.append(employee.unit_id)

    filters = dict(
        organisation_id=employee.organisation_id,
        submitter_type=employee.principal,
        unit_ids=unit_ids,
        name=name,
        form_type=form_type,
    )
    if my_status:
        # my_status is worked out per form below, not in SQL, so filtering by
        # it pages over every assigned form; paging first would return short
        # pages and a total that ignores the filter
        forms = repository.list_forms_assigned(db, **filters, limit=None, offset=0)
        total = None
    else:
        forms = repository.list_forms_assigned(db, **filters, limit=limit, offset=offset)
        total = repository.count_forms_assigned(db, **filters)

    if not forms:
        return [], total or 0

    from sqlalchemy import and_, or_

    from modules.submissions.service import used_statuses

    from . import behaviour

    form_ids = [f.id for f in forms]
    # an anonymous form's attempts carry the caller's keyed stand-in instead of their id
    keys = [behaviour.respondent_key(fid, "employee", employee.id) for fid in form_ids]
    # only what the status needs, not the answers
    rows = db.execute(
        select(
            Submission.form_id, Submission.status, Submission.expires_at, Submission.submitted_at
        ).where(
            Submission.form_id.in_(form_ids),
            or_(
                Submission.user_id == employee.id,
                and_(Submission.user_id.is_(None), Submission.respondent_key.in_(keys)),
            ),
        )
    ).all()

    by_form: dict[int, list] = {}
    for s in rows:
        by_form.setdefault(s.form_id, []).append(s)

    now = datetime.now(timezone.utc)
    items: list[dict] = []
    for form in forms:
        subs = by_form.get(form.id, [])
        finalized = [s for s in subs if s.status in ("submitted", "late")]
        open_sub = next((s for s in subs if s.status == "in_progress"), None)
        if open_sub and form.type == "exam" and open_sub.expires_at and open_sub.expires_at < now:
            my_status_val = "expired"
        elif open_sub:
            my_status_val = "in_progress"
        elif finalized:
            last = max(finalized, key=lambda s: s.submitted_at or datetime.min)
            my_status_val = last.status
        elif any(s.status == "expired" for s in subs):
            my_status_val = "expired"
        else:
            my_status_val = "not_started"

        if my_status and my_status_val != my_status:
            continue

        counted = used_statuses(form)
        used = sum(1 for s in subs if s.status in counted)
        if my_status_val == "expired" and open_sub is not None and form.type == "exam":
            used += 1  # out of time, not marked yet
            open_sub = None
        limit = behaviour.max_attempts(form)
        state = behaviour.availability(form)
        dates = behaviour.settings_of(form)
        items.append(
            {
                "id": form.id,
                "name": form.name,
                "type": form.type,
                "is_active": form.is_active,
                "is_archived": form.is_archived,
                "submitter_type": form.submitter_type or [],
                "time_limit_minutes": form.time_limit_minutes,
                "max_attempts": limit,
                "results_revealed": form.results_revealed,
                "created_at": form.created_at,
                "created_by": form.created_by,
                "my_status": my_status_val,
                "attempts_used": used,
                "availability": state,
                "opens_at": dates.opens_at,
                "closes_at": dates.closes_at,
                "can_start": state == behaviour.OPEN
                and (open_sub is not None or limit is None or used < limit),
            }
        )

    if my_status:
        return items[offset:offset + limit], len(items)
    return items, total


# --- prefilled links (T2.2.7) -------------------------------------------------

MAX_PREFILL_TOKEN_LENGTH = 4000


def create_prefill_link(
    db: Session, *, form_id: int, payload: PrefillLinkCreate, employee: EmployeePrincipal
) -> PrefillLinkRead:
    """Signs hidden values and starting answers for the form's published
    version. Only declared hidden fields may be set, and answers must fit
    their questions (as a draft would)."""
    from datetime import timedelta

    from modules.submissions.answer_rules import validate_answer_values

    from . import behaviour

    form = get_form(db, form_id, organisation_id=employee.organisation_id)
    if not access.can_manage_form(employee, form):
        raise AppError(403, "forms.manage_denied")
    view = published(form)
    if view is None:
        raise AppError(409, "forms.prefill_unpublished")
    declared = {h.key for h in behaviour.settings_of(form).hidden_fields}
    unknown = [k for k in payload.hidden if k not in declared]
    if unknown:
        raise AppError(422, "forms.unknown_hidden_field", key=unknown[0])
    from .dto import DISPLAY_TYPES

    answerable = {str(f.id) for f in view.fields if f.type not in DISPLAY_TYPES}
    stray = [k for k in payload.answers if k not in answerable]
    if stray:
        raise AppError(422, "forms.prefill_unknown_question", id=stray[0])
    validate_answer_values(view, payload.answers, draft=True)
    if any(f.type == "file" and str(f.id) in payload.answers for f in view.fields):
        raise AppError(422, "forms.prefill_file_question")
    from modules.submissions import subject as subjects

    subjects.ensure_link_subject(
        db, form.organisation_id,
        employee_id=payload.subject_employee_id, unit_id=payload.subject_unit_id,
    )

    expires_at = (
        datetime.now(timezone.utc) + timedelta(days=payload.expires_in_days)
        if payload.expires_in_days else None
    )
    token = behaviour.prefill_token(
        form.id, hidden=payload.hidden, answers=payload.answers, expires_at=expires_at,
        subject_employee_id=payload.subject_employee_id, subject_unit_id=payload.subject_unit_id,
    )
    if len(token) > MAX_PREFILL_TOKEN_LENGTH:
        raise AppError(422, "forms.prefill_too_long")
    # the values may name people: only which keys were set is logged
    audit.record(
        db, "form.prefill_link_created", entity=form,
        data={
            "hidden_keys": sorted(payload.hidden),
            "answers": len(payload.answers),
            "expires_at": expires_at.isoformat() if expires_at else None,
            "subject_employee_id": payload.subject_employee_id,
            "subject_unit_id": payload.subject_unit_id,
        },
    )
    db.commit()
    return PrefillLinkRead(token=token, expires_at=expires_at)
