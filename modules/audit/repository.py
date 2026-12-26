import base64
import uuid
from datetime import datetime
from typing import Any, Iterable, Optional, Sequence

from sqlalchemy import BigInteger, Row, String, and_, case, cast, delete, func, or_, select, text, tuple_
from sqlalchemy.orm import Session

from modules.employees.model import Employee
from modules.forms.model import Form
from modules.roles.model import Role
from modules.submissions.model import Submission
from modules.units.model import Unit
from modules.workflow_tasks.model import WorkflowTask

from .model import AuditEvent as AE

# made by who sent a response: on an anonymous one, the actor is that person
RESPONDENT_ACTIONS = ("submission.edited", "workflow.task_resubmitted")
# made by whoever had the task, which can be the sender's own (_somebody_elses)
TASK_ACTIONS = ("workflow.task_claimed", "workflow.task_decided")


def encode_cursor(row: AE) -> str:
    raw = f"{row.occurred_at.isoformat()}|{row.id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, int]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        when, _, row_id = base64.urlsafe_b64decode(padded.encode()).decode().partition("|")
        return datetime.fromisoformat(when), int(row_id)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("invalid cursor") from exc


def _escaped(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _somebody_elses() -> Any:
    """Not a task the workflow gave to whoever sent the response, as in
    workflow_tasks.service._is_senders. After retention nobody can tell, so
    then it is taken for one."""
    rule = WorkflowTask.trace["kind"].as_string()
    return and_(
        WorkflowTask.kind != "revision", rule.is_not(None),
        or_(rule != "requester", WorkflowTask.trace["reassigned"].as_string().is_not(None)),
    )


def tasks_of_others(db: Session, ids: Iterable[int], *, organisation_id: Optional[int]) -> set[int]:
    """Which of these workflow tasks weren't the sender's own."""
    wanted = sorted(ids)
    if not wanted:
        return set()
    stmt = select(WorkflowTask.id).where(WorkflowTask.id.in_(wanted), _somebody_elses())
    if organisation_id is not None:
        stmt = stmt.where(WorkflowTask.organisation_id == organisation_id)
    return set(db.execute(stmt).scalars().all())


def _sender_may_be_named() -> Any:
    """The entry isn't the sender's own, or its response is a named one: the
    rule of access.anonymous_rows and access.sender_rows, for a filter. One it
    can't tell stays out."""
    response = case(
        (AE.entity_type == "submission", AE.entity_id), else_=AE.data["submission_id"].as_integer()
    )
    anonymous = func.coalesce(func.lower(cast(Form.settings["anonymous"].as_string(), String)), "false")
    named = (
        select(Submission.id)
        .join(Form, Form.id == Submission.form_id)
        .where(
            Submission.id == response,
            or_(
                Submission.user_id.is_not(None), Submission.customer_id.is_not(None),
                func.coalesce(Submission.respondent_key, "") == "",
            ),
            or_(Form.type != "questionnaire", anonymous.not_in(("true", "1"))),
        )
        .exists()
    )
    anothers = (
        select(WorkflowTask.id)
        .where(
            WorkflowTask.id == cast(AE.data["task_id"].as_string(), BigInteger),
            WorkflowTask.organisation_id == AE.organisation_id, _somebody_elses(),
        )
        .exists()
    )
    return or_(
        AE.action.not_in((*RESPONDENT_ACTIONS, *TASK_ACTIONS)), named, and_(AE.action.in_(TASK_ACTIONS), anothers)
    )


def list_events(
    db: Session,
    *,
    organisation_id: Optional[int],
    min_severity: Optional[int] = None,
    severities: Optional[Sequence[int]] = None,
    actions: Optional[Sequence[str]] = None,
    action_prefix: Optional[str] = None,
    exclude_action_prefixes: Sequence[str] = (),
    entity_type: Optional[str] = None,
    entity_id: Optional[int] = None,
    actor_id: Optional[int] = None,
    correlation_id: Optional[uuid.UUID] = None,
    occurred_from: Optional[datetime] = None,
    occurred_to: Optional[datetime] = None,
    cursor: Optional[str] = None,
    limit: int = 50,
) -> tuple[list[AE], Optional[str]]:
    """Newest first, keyset-paged on (occurred_at, id), so a page deep in the
    log costs the same as the first. `organisation_id` None means
    platform-level entries (no organisation), never "every organisation"."""
    stmt = select(AE)
    if organisation_id is None:
        stmt = stmt.where(AE.organisation_id.is_(None))
    else:
        stmt = stmt.where(AE.organisation_id == organisation_id)
    if min_severity is not None:
        stmt = stmt.where(AE.severity >= min_severity)
    if severities:
        stmt = stmt.where(AE.severity.in_(severities))
    if actions:
        stmt = stmt.where(AE.action.in_(actions))
    if action_prefix:
        stmt = stmt.where(AE.action.like(_escaped(action_prefix) + "%", escape="\\"))
    for prefix in exclude_action_prefixes:
        stmt = stmt.where(AE.action.not_like(_escaped(prefix) + "%", escape="\\"))
    if entity_type:
        stmt = stmt.where(AE.entity_type == entity_type)
    if entity_id is not None:
        stmt = stmt.where(AE.entity_id == entity_id)
    if actor_id is not None:
        stmt = stmt.where(AE.actor_id == actor_id)
    if correlation_id is not None:
        stmt = stmt.where(AE.correlation_id == correlation_id)
    if actor_id is not None or correlation_id is not None:
        # both would find what the entry itself doesn't say
        stmt = stmt.where(_sender_may_be_named())
    if occurred_from is not None:
        stmt = stmt.where(AE.occurred_at >= occurred_from)
    if occurred_to is not None:
        stmt = stmt.where(AE.occurred_at < occurred_to)
    if cursor:
        when, row_id = decode_cursor(cursor)
        stmt = stmt.where(tuple_(AE.occurred_at, AE.id) < tuple_(when, row_id))
    stmt = stmt.order_by(AE.occurred_at.desc(), AE.id.desc()).limit(limit + 1)
    rows = list(db.execute(stmt).scalars().all())
    more = len(rows) > limit
    rows = rows[:limit]
    return rows, encode_cursor(rows[-1]) if more and rows else None


def responses(db: Session, ids: Iterable[int], *, organisation_id: Optional[int]) -> list[Row]:
    """What says whether these responses are anonymous now. Each reads like a
    Submission and like its Form for that (submissions.service.is_anonymous_row,
    forms.behaviour.is_anonymous)."""
    wanted = sorted(ids)
    if not wanted:
        return []
    stmt = (
        select(
            Submission.id, Submission.user_id, Submission.customer_id, Submission.contact, Submission.respondent_key,
            Form.type, Form.settings,
        )
        .join(Form, Form.id == Submission.form_id)
        .where(Submission.id.in_(wanted))
    )
    if organisation_id is not None:
        stmt = stmt.where(Submission.organisation_id == organisation_id, Form.organisation_id == organisation_id)
    return list(db.execute(stmt).all())


def names(
    db: Session, *, organisation_id: Optional[int], wanted: dict[str, set[int]]
) -> dict[str, dict[int, str]]:
    """Current names of the records a page mentions, one query per kind,
    limited to the reader's organisation (platform readers: any)."""
    found: dict[str, dict[int, str]] = {}

    def scoped(stmt, model):
        return stmt if organisation_id is None else stmt.where(model.organisation_id == organisation_id)

    if wanted.get("employee"):
        stmt = scoped(
            select(Employee.id, Employee.first_name, Employee.last_name).where(Employee.id.in_(wanted["employee"])),
            Employee,
        )
        found["employee"] = {
            r.id: " ".join(p for p in (r.first_name, r.last_name) if p) or f"#{r.id}" for r in db.execute(stmt)
        }
    for kind, model in (("role", Role), ("unit", Unit), ("form", Form)):
        if wanted.get(kind):
            stmt = scoped(select(model.id, model.name).where(model.id.in_(wanted[kind])), model)
            found[kind] = {r.id: r.name for r in db.execute(stmt)}
    return found


def count_failed_logins(db: Session, *, ip: str, since: datetime) -> int:
    stmt = (
        select(func.count())
        .select_from(AE)
        .where(and_(AE.action == "auth.login_failed", AE.ip == ip, AE.occurred_at >= since))
    )
    return int(db.execute(stmt).scalar_one())


def purge(db: Session, *, severity: int, before: datetime, batch_size: int) -> int:
    """Deletes one severity's entries older than `before`, a batch per
    transaction. The append-only trigger allows DELETE only while
    cx.audit_purge is on, which is set for each batch's transaction alone."""
    total = 0
    while True:
        db.execute(text("SELECT set_config('cx.audit_purge', 'on', true)"))
        batch = (
            select(AE.id)
            .where(AE.severity == severity)
            .where(AE.occurred_at < before)
            .limit(batch_size)
            .scalar_subquery()
        )
        result = db.execute(delete(AE).where(AE.id.in_(batch)))
        db.commit()
        total += result.rowcount or 0
        if (result.rowcount or 0) < batch_size:
            return total
