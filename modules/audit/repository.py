import base64
import uuid
from datetime import datetime, timedelta
from typing import Any, Iterable, Optional, Sequence

from sqlalchemy import BigInteger, Row, String, and_, case, cast, delete, func, or_, select, text, tuple_, update
from sqlalchemy.orm import Session

from modules.employees.model import Employee
from modules.forms.model import Form
from modules.roles.model import Role
from modules.submissions.model import Submission
from modules.units.model import Unit
from modules.workflow_tasks.model import WorkflowTask
from modules.workflows.model import Workflow, WorkflowInstance, WorkflowVersion

from .model import AuditEvent as AE

# made by who sent a response: on an anonymous one, the actor is that person
RESPONDENT_ACTIONS = ("submission.edited", "workflow.task_resubmitted")
# made by whoever had the task, whose name can say who the sender is (_somebody_elses)
TASK_ACTIONS = (
    "workflow.task_claimed", "workflow.task_decided", "workflow.deadline_paused", "workflow.deadline_resumed",
)
# of these, the ones also made on a form task, by who can be its answerer (access.answerer_rows)
FORM_TASK_ACTIONS = ("workflow.task_claimed", "workflow.deadline_paused", "workflow.deadline_resumed")
# from one person to another: the data names both
MOVED_ACTIONS = ("workflow.task_reassigned", "workflow.task_delegated", "workflow.task_undelegated")
# somebody filled in a form for a run: its time finds that response, and so who
ANSWERED = "workflow.task_answered"
# left out of the log for an anonymous response: besides ANSWERED, that a task
# went to a delegate or came back. Next to the delegation's own entry it would
# say whose task it was, and by that who the sender is
UNTOLD = (ANSWERED, "workflow.task_delegated", "workflow.task_undelegated")


def encode_cursor(row: AE) -> str:
    """Only the entry's id, which the page shows: its exact time may be one the
    reader isn't told (access.dated_rows)."""
    return base64.urlsafe_b64encode(str(row.id).encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> int:
    try:
        row_id = int(base64.urlsafe_b64decode((cursor + "=" * (-len(cursor) % 4)).encode()).decode())
    except (ValueError, UnicodeError) as exc:
        raise ValueError("invalid cursor") from exc
    if not 0 < row_id < 2**63:
        raise ValueError("invalid cursor")
    return row_id


def _escaped(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _somebody_elses() -> Any:
    """Not a task whose name says who sent an anonymous response: its
    workflow never knew who that was, and didn't give it to them as the sender
    (workflow_tasks.service._names_sender, in SQL). After retention nobody can
    tell, so then it is taken for one."""
    trace = WorkflowTask.trace
    rule, moved = trace["kind"].as_string(), trace["reassigned"].as_string().is_not(None)
    unknown = (
        select(WorkflowInstance.id)
        .where(WorkflowInstance.id == WorkflowTask.instance_id, WorkflowInstance.requester_id.is_(None))
        .exists()
    )
    return and_(WorkflowTask.kind != "revision", rule.is_not(None), or_(rule != "requester", moved), unknown)


def tasks_of_others(db: Session, ids: Iterable[int], *, organisation_id: Optional[int]) -> set[int]:
    """Which of these workflow tasks have a name that doesn't tell the sender."""
    wanted = sorted(ids)
    if not wanted:
        return set()
    stmt = select(WorkflowTask.id).where(WorkflowTask.id.in_(wanted), _somebody_elses())
    if organisation_id is not None:
        stmt = stmt.where(WorkflowTask.organisation_id == organisation_id)
    return set(db.execute(stmt).scalars().all())


def form_tasks(db: Session, ids: Iterable[int], *, organisation_id: int) -> list[Row]:
    """Those of these workflow tasks that ask for a form, each as (id, node_id,
    document): the node of its version's document names the form."""
    wanted = sorted(ids)
    if not wanted:
        return []
    stmt = (
        select(WorkflowTask.id, WorkflowTask.node_id, WorkflowVersion.document)
        .join(WorkflowInstance, WorkflowInstance.id == WorkflowTask.instance_id)
        .join(WorkflowVersion, WorkflowVersion.id == WorkflowInstance.version_id)
        .where(
            WorkflowTask.id.in_(wanted), WorkflowTask.kind == "form",
            WorkflowTask.organisation_id == organisation_id, WorkflowInstance.organisation_id == organisation_id,
        )
    )
    return list(db.execute(stmt).all())


def runs(db: Session, ids: Iterable[int], *, organisation_id: int) -> list[Row]:
    """These runs of workflows, each as (id, parent_id, requester_id, document)."""
    wanted = sorted(ids)
    if not wanted:
        return []
    stmt = (
        select(
            WorkflowInstance.id, WorkflowInstance.parent_id, WorkflowInstance.requester_id, WorkflowVersion.document,
        )
        .join(WorkflowVersion, WorkflowVersion.id == WorkflowInstance.version_id)
        .where(WorkflowInstance.id.in_(wanted), WorkflowInstance.organisation_id == organisation_id)
    )
    return list(db.execute(stmt).all())


def _response() -> Any:
    """The response an entry is about; null: none."""
    return case((AE.entity_type == "submission", AE.entity_id), else_=AE.data["submission_id"].as_integer())


def _is_named() -> Any:
    """The response an entry is about isn't anonymous now (access.anonymous_rows)."""
    anonymous = func.coalesce(func.lower(cast(Form.settings["anonymous"].as_string(), String)), "false")
    return (
        select(Submission.id)
        .join(Form, Form.id == Submission.form_id)
        .where(
            Submission.id == _response(),
            or_(
                Submission.user_id.is_not(None), Submission.customer_id.is_not(None),
                func.coalesce(Submission.respondent_key, "") == "",
            ),
            or_(Form.type != "questionnaire", anonymous.not_in(("true", "1"))),
        )
        .exists()
    )


def _sender_may_be_named() -> Any:
    """The entry's name doesn't tell the sender, or its response is a named one: the
    rule of access.anonymous_rows and access.sender_rows, for a filter. One it
    can't tell stays out, and so does every form task somebody took: which form
    it asks for, and whether that is anonymous now, is in no column."""
    task = select(WorkflowTask.id).where(
        WorkflowTask.id == cast(AE.data["task_id"].as_string(), BigInteger),
        WorkflowTask.organisation_id == AE.organisation_id,
    )
    return and_(
        or_(
            AE.action.not_in((*RESPONDENT_ACTIONS, *TASK_ACTIONS)), _is_named(),
            and_(AE.action.in_(TASK_ACTIONS), task.where(_somebody_elses()).exists()),
        ),
        or_(AE.action.not_in(FORM_TASK_ACTIONS), ~task.where(WorkflowTask.kind == "form").exists()),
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
    workflow_id: Optional[int] = None,
    correlation_id: Optional[uuid.UUID] = None,
    occurred_from: Optional[datetime] = None,
    occurred_to: Optional[datetime] = None,
    kept: Optional[Any] = None,
    cursor: Optional[str] = None,
    limit: int = 50,
) -> tuple[list[AE], Optional[str]]:
    """Newest first, keyset-paged on (occurred_at, id), so a page deep in the
    log costs the same as the first. `organisation_id` None means
    platform-level entries (no organisation), never "every organisation".
    `kept`: the responses the reader mustn't find out about
    (submissions.service.kept_from_subject), whose entries are left out here,
    as a page that came back shorter would tell of them."""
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
    if workflow_id is not None:
        # the workflow itself (and its versions), and what its runs did
        stmt = stmt.where(or_(
            and_(AE.entity_type == "workflow", AE.entity_id == workflow_id),
            and_(AE.entity_type == "workflow_instance", AE.data["workflow_id"].as_integer() == workflow_id),
        ))
    if correlation_id is not None:
        stmt = stmt.where(AE.correlation_id == correlation_id)
    if kept is not None:
        stmt = stmt.where(or_(_response().is_(None), _response().not_in(kept)))
    stmt = stmt.where(or_(AE.action.not_in(UNTOLD), _response().is_(None), _is_named()))
    if actor_id is not None or correlation_id is not None:
        # both would find what the entry itself doesn't say
        stmt = stmt.where(_sender_may_be_named())
    # an entry that may say only its day is found by that day, or narrowing these
    # down would give its time. The plain bounds are for the index
    senderless = select(WorkflowInstance.id).where(
        WorkflowInstance.id == AE.entity_id, WorkflowInstance.organisation_id == AE.organisation_id,
        WorkflowInstance.requester_id.is_(None),
    )
    dated = and_(
        AE.entity_type == "workflow_instance", _response().is_not(None), ~_is_named(), ~senderless.exists(),
    )
    shown = case((dated, func.date_trunc("day", AE.occurred_at, "UTC")), else_=AE.occurred_at)
    if occurred_from is not None:
        stmt = stmt.where(AE.occurred_at >= occurred_from, shown >= occurred_from)
    if occurred_to is not None:
        stmt = stmt.where(AE.occurred_at < occurred_to + timedelta(days=1), shown < occurred_to)
    if cursor:
        row_id = decode_cursor(cursor)
        mine = AE.organisation_id.is_(None) if organisation_id is None else AE.organisation_id == organisation_id
        when = db.scalar(select(AE.occurred_at).where(AE.id == row_id, mine))
        if when is None:
            raise ValueError("invalid cursor")
        stmt = stmt.where(tuple_(AE.occurred_at, AE.id) < tuple_(when, row_id))
    stmt = stmt.order_by(AE.occurred_at.desc(), AE.id.desc()).limit(limit + 1)
    rows = list(db.execute(stmt).scalars().all())
    more = len(rows) > limit
    rows = rows[:limit]
    return rows, encode_cursor(rows[-1]) if more and rows else None


def has_workflow(db: Session, workflow_id: int, organisation_id: int) -> bool:
    stmt = select(Workflow.id).where(Workflow.id == workflow_id, Workflow.organisation_id == organisation_id)
    return db.scalar(stmt) is not None


def lock_unchecked_runs(db: Session, *, before: datetime, limit: int) -> list[Row]:
    """Runs with a chain not checked since `before`, the longest ago first,
    held until the commit. Only for the nightly check's system session."""
    stmt = (
        select(
            WorkflowInstance.id, WorkflowInstance.organisation_id, WorkflowInstance.chain_seq,
            WorkflowInstance.chain_hash, WorkflowInstance.started_at,
        )
        .where(
            WorkflowInstance.chain_seq.is_not(None),
            or_(WorkflowInstance.chain_checked_at.is_(None), WorkflowInstance.chain_checked_at < before),
        )
        .order_by(WorkflowInstance.chain_checked_at.asc().nulls_first(), WorkflowInstance.id)
        .limit(limit)
        .with_for_update(skip_locked=True, key_share=True)
    )
    return list(db.execute(stmt).all())


def chained_events(db: Session, instance_ids: Sequence[int], *, organisation_ids: set[int]) -> list[AE]:
    """Everything about these runs, also entries outside the chain."""
    stmt = select(AE).where(
        AE.organisation_id.in_(organisation_ids), AE.entity_type == "workflow_instance",
        AE.entity_id.in_(instance_ids),
    )
    return list(db.scalars(stmt))


def chained_since(db: Session) -> Optional[datetime]:
    """When the first entry that is still there was chained."""
    return db.scalar(select(func.min(AE.occurred_at)).where(
        AE.entity_type == "workflow_instance", AE.hash.is_not(None)
    ))


def recorded_findings(
    db: Session, instance_ids: Sequence[int], *, organisation_ids: set[int]
) -> set[tuple[int, int, str, int]]:
    """What the check has already recorded about these runs, as (organisation,
    instance, what, number)."""
    instance = AE.data["instance_id"].as_integer()
    stmt = select(AE.organisation_id, AE.data).where(
        AE.organisation_id.in_(organisation_ids), AE.action == "audit.tampering_found", instance.in_(instance_ids),
    )
    return {(org, data["instance_id"], data["problem"], data["seq"]) for org, data in db.execute(stmt)}


def mark_checked(db: Session, instance_ids: Sequence[int], *, at: datetime) -> None:
    # updated_at is when the run last moved, which this doesn't
    db.execute(
        update(WorkflowInstance)
        .where(WorkflowInstance.id.in_(instance_ids))
        .values(chain_checked_at=at, updated_at=WorkflowInstance.updated_at)
    )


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


def readable_responses(
    db: Session, ids: Iterable[int], *, organisation_id: int, every_form: bool, reader_id: int,
    conditions: Sequence[Any],
) -> set[int]:
    """Which of these responses the reader may review: of any form, or only of
    those they made, within `conditions` (submissions.service.reviewer_conditions).
    Never what they sent themselves."""
    wanted = sorted(ids)
    if not wanted:
        return set()
    stmt = (
        select(Submission.id)
        .join(Form, Form.id == Submission.form_id)
        .where(
            Submission.id.in_(wanted), Submission.organisation_id == organisation_id,
            Form.organisation_id == organisation_id, Submission.user_id.is_distinct_from(reader_id), *conditions,
        )
    )
    if not every_form:
        stmt = stmt.where(Form.created_by == reader_id)
    return set(db.scalars(stmt))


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
