"""Audit log (E1.8): record what happened, and read it back.

Recording happens inside the caller's transaction: `record()` adds an
AuditEvent to the session and the caller's commit saves it with the data it
describes (or neither). Who, from where and in which request come from
common.request_context unless given.

Change logs, Odoo-style, for the models listed in catalogue.TRACKED:

    before = audit.snapshot(role)
    role.name = "Supervisor"
    audit.record_changes(db, role, before)   # role.updated {"name": ["Manager", "Supervisor"]}
    db.commit()

Who reads it: holders of audit:read see their organisation's log; platform
admins may also read platform-level entries (no organisation).
"""

import copy
import csv
import io
import json
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Optional

from sqlalchemy.orm import Session

from common.errors import AppError
from common import request_context
from config import AuditEnv
from modules.auth.dto import EmployeePrincipal

from . import repository
from .catalogue import ACTIONS, ENTITY_TYPES, TRACKED, Severity, Tracked, action as get_action, tracked_for
from .dto import (
    ActionInfo, AuditCatalogue, AuditEventRead, AuditExportQuery, AuditPage, AuditQuery, Change, EntityInfo,
    SeverityInfo,
)
from .model import AuditEvent

_UNSET: Any = object()
_HIDDEN = {"hidden": True}
_NESTED_DEPTH = 3


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- values ---------------------------------------------------------------------


def _short(value: Any, depth: int = 0) -> Any:
    """A value as it's stored in the log: plain JSON, long text cut, long
    lists cut, and anything still too large replaced by its size."""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if value == value and value not in (float("inf"), float("-inf")) else str(value)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, Enum):
        return _short(value.value, depth)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, str):
        limit = AuditEnv.AUDIT_MAX_TEXT_CHARS
        return value if len(value) <= limit else value[:limit] + "…"
    if depth > _NESTED_DEPTH:
        return "…"
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        limit = AuditEnv.AUDIT_MAX_LIST_ITEMS
        out = [_short(v, depth + 1) for v in items[:limit]]
        if len(items) > limit:
            out.append(f"…(+{len(items) - limit})")
        return out
    if isinstance(value, dict):
        return {str(k): _short(v, depth + 1) for k, v in value.items()}
    return _short(str(value), depth)


def _bounded(value: Any) -> Any:
    value = _short(value)
    size = len(json.dumps(value, ensure_ascii=False, default=str))
    if size > AuditEnv.AUDIT_MAX_VALUE_BYTES:
        return {"too_large": size}
    return value


def value(v: Any) -> Any:
    """A value as the change log stores it, for callers that build their own
    `changes` (e.g. a form's answer key)."""
    return _bounded(v)


def _as_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set, frozenset)):
        return list(value)
    return [value]


def _same(a: Any, b: Any) -> bool:
    if a is None and b is None:
        return True
    try:
        return a == b
    except Exception:
        return False


def _diff_value(changes: dict, key: str, old: Any, new: Any, spec: Tracked, field: str, depth: int) -> None:
    if _same(old, new):
        return
    if field in spec.hidden:
        changes[key] = dict(_HIDDEN)
        return
    if field in spec.sets:
        before, after = _as_list(old), _as_list(new)
        added = [v for v in after if v not in before]
        removed = [v for v in before if v not in after]
        if added or removed:
            changes[key] = {"added": _bounded(added), "removed": _bounded(removed)}
        return
    # settings-like documents: one entry per changed leaf, as a dotted key
    if isinstance(old, dict) and isinstance(new, dict) and depth < _NESTED_DEPTH:
        for k in sorted(set(old) | set(new), key=str):
            _diff_value(changes, f"{key}.{k}", old.get(k), new.get(k), spec, field, depth + 1)
        return
    changes[key] = [_bounded(old), _bounded(new)]


def diff(spec: Tracked, before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """The change log between two snapshots: only the tracked fields that
    differ, in the stored format (see AuditEvent.changes)."""
    changes: dict[str, Any] = {}
    for field in spec.fields:
        _diff_value(changes, field, before.get(field), after.get(field), spec, field, 0)
    return changes


def snapshot(obj: object) -> dict[str, Any]:
    """The tracked fields of a record, before a change."""
    spec = tracked_for(obj)
    return {f: copy.deepcopy(getattr(obj, f, None)) for f in spec.fields}


# --- recording ------------------------------------------------------------------


def _organisation_of(obj: object, spec: Tracked) -> Optional[int]:
    return getattr(obj, spec.organisation_attr, None) if spec.organisation_attr else None


def record(
    db: Session,
    action: str,
    *,
    entity: object = None,
    entity_type: Optional[str] = None,
    entity_id: Optional[int] = None,
    organisation_id: Optional[int] = _UNSET,
    actor_id: Optional[int] = _UNSET,
    severity: "Severity | str | None" = None,
    changes: Optional[dict[str, Any]] = None,
    data: Optional[dict[str, Any]] = None,
    ip: Optional[str] = _UNSET,
) -> AuditEvent:
    """Adds an entry to the caller's session. Does not commit.

    `entity` is a tracked record (its type, id and organisation are read
    from it); otherwise name the entity with entity_type and entity_id. The
    organisation, actor and IP default to the current request's."""
    definition = get_action(action)
    ctx = request_context.current()
    if entity is not None:
        spec = tracked_for(entity)
        entity_type = entity_type or spec.entity_type
        entity_id = entity_id if entity_id is not None else getattr(entity, "id", None)
        if organisation_id is _UNSET:
            organisation_id = _organisation_of(entity, spec)
    if organisation_id is _UNSET:
        organisation_id = ctx.organisation_id
    event = AuditEvent(
        occurred_at=_now(),
        organisation_id=organisation_id,
        severity=int(Severity.parse(severity) if severity is not None else definition.severity),
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        actor_id=ctx.actor_id if actor_id is _UNSET else actor_id,
        ip=ctx.ip if ip is _UNSET else ip,
        correlation_id=ctx.correlation_id,
        changes=changes or None,
        data=_bounded(data) if data else None,
    )
    db.add(event)
    return event


def _escalated(spec: Tracked, action: str, changes: dict[str, Any]) -> Severity:
    severity = get_action(action).severity
    for key in changes:
        field = key.split(".", 1)[0]
        if field in spec.escalate:
            severity = max(severity, spec.escalate[field])
    return severity


def record_changes(
    db: Session,
    obj: object,
    before: dict[str, Any],
    *,
    action: Optional[str] = None,
    data: Optional[dict[str, Any]] = None,
) -> Optional[AuditEvent]:
    """Records what changed on a tracked record since `before` (a snapshot):
    "<entity>.updated" by default. Records nothing when no tracked field
    changed."""
    spec = tracked_for(obj)
    changes = diff(spec, before, snapshot(obj))
    if not changes:
        return None
    action = action or f"{spec.entity_type}.updated"
    return record(db, action, entity=obj, changes=changes, data=data,
                  severity=_escalated(spec, action, changes))


def _title(obj: object, spec: Tracked) -> Optional[dict[str, Any]]:
    if spec.title_attr and getattr(obj, spec.title_attr, None):
        return {"title": _short(getattr(obj, spec.title_attr))}
    return None


def record_created(db: Session, obj: object, *, data: Optional[dict[str, Any]] = None) -> AuditEvent:
    """"<entity>.created", with the tracked fields it was created with. The
    record needs its id, so it is flushed first if it has none."""
    spec = tracked_for(obj)
    if getattr(obj, "id", None) is None:
        db.flush()
    changes = diff(spec, {}, snapshot(obj))
    action = f"{spec.entity_type}.created"
    return record(db, action, entity=obj, changes=changes,
                  data={**(_title(obj, spec) or {}), **(data or {})} or None,
                  severity=_escalated(spec, action, changes))


def record_deleted(db: Session, obj: object, *, data: Optional[dict[str, Any]] = None) -> AuditEvent:
    """"<entity>.deleted", with the tracked values it had (call it before
    the row is gone)."""
    spec = tracked_for(obj)
    changes = diff(spec, snapshot(obj), {})
    return record(db, f"{spec.entity_type}.deleted", entity=obj, changes=changes,
                  data={**(_title(obj, spec) or {}), **(data or {})} or None)


def failed_login_severity(db: Session, ip: Optional[str]) -> Severity:
    """WARNING, or ERROR once this IP has failed AUDIT_FAILED_LOGIN_ALERT
    times within the window (this attempt included)."""
    if not ip:
        return Severity.WARNING
    since = _now() - timedelta(minutes=AuditEnv.AUDIT_FAILED_LOGIN_WINDOW_MINUTES)
    earlier = repository.count_failed_logins(db, ip=ip, since=since)
    return Severity.ERROR if earlier + 1 >= AuditEnv.AUDIT_FAILED_LOGIN_ALERT else Severity.WARNING


# --- reading --------------------------------------------------------------------


def _changes(raw: Optional[dict[str, Any]]) -> list[Change]:
    out = []
    for key, value in (raw or {}).items():
        if isinstance(value, list) and len(value) == 2:
            out.append(Change(field=key, kind="value", old=value[0], new=value[1]))
        elif isinstance(value, dict) and value.get("hidden"):
            out.append(Change(field=key, kind="hidden"))
        elif isinstance(value, dict) and ("added" in value or "removed" in value):
            out.append(Change(field=key, kind="set", added=value.get("added") or [],
                              removed=value.get("removed") or []))
        else:
            out.append(Change(field=key, kind="value", old=None, new=value))
    return out


def _refs_wanted(rows: list[AuditEvent], by_sender: frozenset[int] = frozenset()) -> dict[str, set[int]]:
    """Ids the page mentions, by kind, so their names can be shown. Who made
    the entries `by_sender` is not among them."""
    wanted: dict[str, set[int]] = {"employee": set(), "role": set(), "unit": set(), "form": set()}

    def add(kind: Optional[str], value: Any) -> None:
        if kind in wanted:
            for v in _as_list(value):
                if isinstance(v, int) and not isinstance(v, bool):
                    wanted[kind].add(v)

    for row in rows:
        if row.id not in by_sender:
            add("employee", row.actor_id)
        add(row.entity_type, row.entity_id)
        refs = REFS.get(row.entity_type or "", {})
        for key, value in (row.changes or {}).items():
            kind = refs.get(key)
            if kind is None:
                continue
            if isinstance(value, list):
                for v in value:
                    add(kind, v)
            elif isinstance(value, dict):
                add(kind, value.get("added"))
                add(kind, value.get("removed"))
    return wanted


# Changed fields that hold ids of other records, so the screen can show
# their names (looked up when read, within the reader's organisation).
REFS: dict[str, dict[str, str]] = {
    "employee": {"role_id": "role", "unit_id": "unit", "manager_id": "employee", "assigned_units": "unit"},
    "unit": {"parent_unit_id": "unit", "head_employee_id": "employee"},
    "form": {"assigned_to_units": "unit"},
    "kiosk": {"form_id": "form", "unit_id": "unit"},
}


# The same for what an entry says besides: who a task went from and to, and
# whose tasks a delegation gives to whom. Only the audit log shows these names.
DATA_REFS: dict[str, tuple[str, ...]] = {
    "workflow_instance": ("from_employee", "to_employee"),
    "task_delegation": ("employee_id", "delegate_id"),
}


def _people_in(items: list[AuditEventRead]) -> set[int]:
    """The employees whom the data of these entries names, as the reader gets
    it: a name for an id that was taken out would say it after all."""
    found = ((item.data or {}).get(key) for item in items for key in DATA_REFS.get(item.entity_type or "", ()))
    return {i for i in found if isinstance(i, int) and not isinstance(i, bool)}


def query(
    db: Session, *, organisation_id: Optional[int], payload: AuditQuery, reader: Optional[EmployeePrincipal] = None,
) -> AuditPage:
    """One organisation's log, or with organisation_id None the platform's
    (entries without an organisation: platform actions, sign-ins to unknown
    accounts). The route decides which the caller may read. Who sent a response
    that is anonymous now isn't told here either, nor which way a workflow went
    by the answers to one that `reader` may not review. One about the reader,
    who neither sent nor reviews it, isn't told of at all."""
    from modules.submissions import service as submissions_service

    from . import access

    if payload.workflow_id is not None and (
        organisation_id is None or not repository.has_workflow(db, payload.workflow_id, organisation_id)
    ):
        raise AppError(404, "workflows.not_found")
    kept = submissions_service.kept_from_subject(reader) if reader is not None else None
    try:
        rows, next_cursor = _list(db, organisation_id, payload, kept)
    except ValueError as exc:  # a cursor that isn't one of ours
        raise AppError(422, "audit.invalid_cursor") from exc
    return _page(db, organisation_id, rows, next_cursor, access.anonymous_rows(db, rows, organisation_id), reader=reader,
                 names_in_data=True)


def _page(
    db: Session, organisation_id: Optional[int], rows: list[AuditEvent], next_cursor: Optional[str],
    anonymous: frozenset[int] = frozenset(), *, reader: Optional[EmployeePrincipal], names_in_data: bool = False, opened: bool = False,
) -> AuditPage:
    """`anonymous`: the ids of the entries about a response that is anonymous
    now. `names_in_data`: also names the people in DATA_REFS. `opened`: they are
    one record's history, which the reader may open (access.py)."""
    from .access import (
        ANONYMOUS_RUN_DATA, ANSWERER_DATA, CONDITION_DATA, REASON_DATA, TABLE_DATA, answerer_rows, dated_rows,
        other_answers_rows, passed_condition, readable_table_rows, sender_rows, unreviewed_rows,
    )
    from modules.workflows.context import by_day, told_error

    # an anonymous one's say even less, below
    told = [r for r in rows if r.id not in anonymous]
    unreviewed = unreviewed_rows(db, told, reader)
    by_others = other_answers_rows(db, [r for r in told if r.id not in unreviewed], organisation_id)
    by_answerer = answerer_rows(db, rows, organisation_id)
    dated = dated_rows(db, [r for r in rows if r.id in anonymous], organisation_id)
    of_table = readable_table_rows(db, rows, reader, organisation_id)
    of_condition = {r.id for r in rows if passed_condition(r)}
    by_sender = sender_rows(db, rows, anonymous, organisation_id) | {
        r.id for r in rows if r.id in by_answerer and r.action in repository.FORM_TASK_ACTIONS
    }
    items = [_read(r) for r in rows]
    for item in items:
        if item.id in by_sender:
            item.actor_id = None
            item.ip = None
            item.correlation_id = None
        if item.id in unreviewed:
            hidden = REASON_DATA | CONDITION_DATA if item.id in of_condition else REASON_DATA
            item.data = {k: v for k, v in (item.data or {}).items() if k not in hidden} or None
        if item.id in by_others:
            item.data = {k: v for k, v in (item.data or {}).items() if k not in CONDITION_DATA} or None
        if item.id in by_answerer:
            item.data = {k: v for k, v in (item.data or {}).items() if k not in ANSWERER_DATA} or None
        if item.entity_type == "workflow_instance" and (item.data or {}).get("error") is not None:
            # why it stopped, but for what the anonymous ones don't say at all
            item.data = {**item.data, "error": told_error(
                item.data["error"], anonymous=False, requester_id=None, reads_table=item.id in of_table,
            )}
        if item.entity_type == "workflow_instance" and item.id not in of_table:
            item.data = {k: v for k, v in (item.data or {}).items() if k not in TABLE_DATA} or None
        if item.id in anonymous and item.entity_type == "workflow_instance":
            item.data = {k: v for k, v in (item.data or {}).items() if k in ANONYMOUS_RUN_DATA} or None
        if item.id in dated:
            # with its id, or its request's, the entries around it would give the time
            item.occurred_at, item.correlation_id = by_day(item.occurred_at), None
            item.id = repository.stand_in(item.id)
    # the platform's own log has no reader here: only platform admins read it
    if reader is not None and not (reader.is_admin or reader.is_platform_admin):
        for item in items:
            _mask(item, opened)
    wanted = _refs_wanted(rows, by_sender)
    if names_in_data:
        wanted["employee"] |= _people_in(items)
    names = repository.names(db, organisation_id=organisation_id, wanted=wanted)
    return AuditPage(
        items=items,
        next_cursor=next_cursor,
        names={kind: {str(k): v for k, v in found.items()} for kind, found in names.items() if found},
    )


def _is_sensitive(item: AuditEventRead, field: str, opened: bool) -> bool:
    # the answer key, and what a response scored or was overridden to. A record's
    # own history has its own rule for both: whoever may open it there may
    if not opened and (item.action == "form.answer_key_changed" or item.entity_type == "submission"):
        return True
    # personal data is stored as "hidden"; this also covers entries that aren't
    root = field.split(".", 1)[0]
    return any(root in spec.hidden for spec in TRACKED.values() if spec.entity_type == item.entity_type)


def _mask(item: AuditEventRead, opened: bool) -> None:
    """Takes out what only an organisation admin may see (E4.4)."""
    masked = item.ip is not None or item.correlation_id is not None
    item.ip = item.correlation_id = None
    changes = []
    for change in item.changes:
        if change.kind != "hidden" and _is_sensitive(item, change.field, opened):
            change, masked = Change(field=change.field, kind="hidden"), True
        changes.append(change)
    if item.data and not opened:
        # a reviewer's own words tell the score, and a request id is masked above
        secret = {"submission": "reason"}.get(item.entity_type or "") or (
            "correlation_id" if item.action == "audit.exported" else None
        )
        if secret is not None and item.data.get(secret) is not None:
            item.data = {k: v for k, v in item.data.items() if k != secret} or None
            masked = True
    item.changes, item.masked = changes, masked


# --- export ---------------------------------------------------------------------

EXPORT_MAX_ROWS = 10_000
_EXPORT_BATCH = 500
_COLUMNS = (
    "id", "occurred_at", "severity", "action", "action_label", "entity_type", "entity_id", "actor_id",
    "actor_name", "ip", "correlation_id", "changes", "data", "masked",
)


def export(db: Session, *, employee: EmployeePrincipal, payload: AuditExportQuery) -> tuple[bytes, bool]:
    """The log as the list shows it to this reader, as CSV, newest first, and
    whether rows were left out. It is read page by page through `query`, so it
    can't show what the list wouldn't. The export is logged."""
    from modules.results.export import _safe_csv

    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(_COLUMNS)
    cursor, count = None, 0
    while True:
        limit = min(_EXPORT_BATCH, EXPORT_MAX_ROWS - count)
        page = query(
            db, organisation_id=employee.organisation_id, reader=employee,
            payload=payload.model_copy(update={"cursor": cursor, "limit": limit}),
        )
        for item in page.items:
            row = item.model_dump(mode="json")
            row["actor_name"] = page.names.get("employee", {}).get(str(item.actor_id))
            for name in ("changes", "data"):
                row[name] = json.dumps(row[name], ensure_ascii=False) if row[name] else None
            writer.writerow([_safe_csv(row[name]) for name in _COLUMNS])
        count += len(page.items)
        cursor = page.next_cursor
        if cursor is None or count >= EXPORT_MAX_ROWS:
            break
    filters = payload.model_dump(mode="json", exclude_none=True, exclude={"cursor", "limit", "format", "correlation_id"})
    record(
        db, "audit.exported", organisation_id=employee.organisation_id, actor_id=employee.id, data=filters or None,
    )
    db.commit()
    return out.getvalue().encode("utf-8-sig"), cursor is not None


# Sign-ins and sign-outs are activity, not changes to the record: they stay
# in the audit log, for audit:read holders only.
_HISTORY_EXCLUDES = ("auth.",)


def record_history(
    db: Session, *, employee: EmployeePrincipal, entity_type: str, entity_id: int,
    cursor: Optional[str], limit: int,
) -> AuditPage:
    """One record's change log, Odoo-style, for anyone who may open the
    record (see access.py). Callers without audit:read don't get the IP
    address and request id of each change."""
    from . import access

    allowed = access.check(db, employee, entity_type, entity_id)
    organisation_id = allowed.organisation_id
    try:
        rows, next_cursor = repository.list_events(
            db, organisation_id=organisation_id, entity_type=entity_type, entity_id=entity_id,
            exclude_action_prefixes=_HISTORY_EXCLUDES, cursor=cursor, limit=limit,
        )
    except ValueError as exc:
        raise AppError(422, "audit.invalid_cursor") from exc
    anonymous = frozenset(r.id for r in rows) if allowed.anonymous else frozenset()
    page = _page(db, organisation_id, rows, next_cursor, anonymous, reader=employee, opened=True)
    for item in page.items:
        if item.action in allowed.masked_actions:
            item.changes = [Change(field=c.field, kind="hidden") for c in item.changes]
            item.data = {k: v for k, v in (item.data or {}).items() if k != "questions"} or None
        if "audit:read" not in (employee.permissions or []):
            item.ip = None
            item.correlation_id = None
    return page


def _list(db: Session, organisation_id: Optional[int], payload: AuditQuery, kept: Optional[Any]):
    return repository.list_events(
        db,
        organisation_id=organisation_id,
        min_severity=int(Severity.parse(payload.min_severity)) if payload.min_severity else None,
        severities=[int(Severity.parse(s)) for s in payload.severities] if payload.severities else None,
        actions=payload.actions,
        action_prefix=payload.action_prefix,
        entity_type=payload.entity_type,
        entity_id=payload.entity_id,
        actor_id=payload.actor_id,
        workflow_id=payload.workflow_id,
        correlation_id=payload.correlation_id,
        occurred_from=payload.occurred_from,
        occurred_to=payload.occurred_to,
        kept=kept,
        cursor=payload.cursor,
        limit=payload.limit,
    )


def _read(r: AuditEvent) -> AuditEventRead:
    return AuditEventRead(
        id=r.id,
        occurred_at=r.occurred_at,
        organisation_id=r.organisation_id,
        severity=Severity(r.severity).label,
        action=r.action,
        # an action renamed or removed from the catalogue still reads
        action_label=ACTIONS[r.action].label if r.action in ACTIONS else r.action,
        entity_type=r.entity_type,
        entity_id=r.entity_id,
        actor_id=r.actor_id,
        ip=str(r.ip) if r.ip is not None else None,
        correlation_id=r.correlation_id,
        changes=_changes(r.changes),
        data=r.data,
    )


def catalogue() -> AuditCatalogue:
    return AuditCatalogue(
        severities=[SeverityInfo(name=s.label, level=int(s)) for s in Severity],
        actions=[ActionInfo(name=n, label=a.label, severity=a.severity.label) for n, a in ACTIONS.items()],
        entity_types=[EntityInfo(name=t) for t in ENTITY_TYPES],
    )


# --- retention ------------------------------------------------------------------


def purge(db: Session) -> dict[str, int]:
    """Deletes entries older than their severity's retention
    (AUDIT_RETENTION_DAYS_*), in batches, and records how many went."""
    counts: dict[str, int] = {}
    now = _now()
    for severity in Severity:
        days = AuditEnv.AUDIT_RETENTION_DAYS.get(severity.label, 0)
        if days <= 0:
            continue
        deleted = repository.purge(
            db, severity=int(severity), before=now - timedelta(days=days),
            batch_size=AuditEnv.AUDIT_PURGE_BATCH_SIZE,
        )
        if deleted:
            counts[severity.label] = deleted
    if counts:
        record(db, "audit.purged", organisation_id=None, actor_id=None, ip=None, data=counts)
        db.commit()
    return counts
