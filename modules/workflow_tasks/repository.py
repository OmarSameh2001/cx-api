from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Literal, Optional

from sqlalchemy import Row, and_, func, or_, select, update
from sqlalchemy.orm import Session

from config import FormsEnv
from modules.auth.dto import EmployeePrincipal
from modules.forms.model import Form
from modules.submissions.model import Submission
from modules.workflows.model import Workflow, WorkflowInstance, WorkflowVersion
from modules.workflows.repository import subscribed

from .model import WorkflowTask

UNFINISHED = ("pending", "open")


# --- for the engine --------------------------------------------------------------


def add_tasks(db: Session, tasks: Iterable[WorkflowTask]) -> None:
    db.add_all(list(tasks))
    db.flush()


def round_tasks(db: Session, instance_id: int, organisation_id: int, round: int) -> list[WorkflowTask]:
    """One round's tasks, in order, as they are now. The caller holds the
    instance's lock, without which none of them changes."""
    stmt = (
        select(WorkflowTask)
        .where(
            WorkflowTask.instance_id == instance_id, WorkflowTask.organisation_id == organisation_id,
            WorkflowTask.round == round,
        )
        .order_by(WorkflowTask.position)
        .execution_options(populate_existing=True)
    )
    return list(db.scalars(stmt))


def cancel_unfinished(db: Session, instance_id: int, organisation_id: int) -> None:
    db.execute(
        update(WorkflowTask)
        .where(
            WorkflowTask.instance_id == instance_id, WorkflowTask.organisation_id == organisation_id,
            WorkflowTask.status.in_(UNFINISHED),
        )
        .values(status="cancelled", timer_at=None)
        .execution_options(synchronize_session=False)
    )


def _timer_due(now: datetime) -> tuple[Any, ...]:
    return (
        WorkflowTask.status == "open", WorkflowTask.timer_at <= now,
        WorkflowInstance.status == "waiting", WorkflowInstance.round == WorkflowTask.round,
        subscribed(WorkflowTask.organisation_id, now),
    )


def due_timers(db: Session, *, now: datetime, limit: int) -> list[tuple[int, int]]:
    """The deadline job's queue: the instances with a reminder or a deadline
    that has come, as (instance id, organisation id). The organisations take
    turns, each with its longest due first (as workflows.repository.due_instances).
    Over every organisation: the caller passes a system session."""
    since = func.min(WorkflowTask.timer_at)
    due = (
        select(
            WorkflowTask.instance_id, WorkflowTask.organisation_id, since.label("since"),
            func.row_number().over(
                partition_by=WorkflowTask.organisation_id, order_by=(since, WorkflowTask.instance_id),
            ).label("turn"),
        )
        .join(WorkflowInstance, WorkflowInstance.id == WorkflowTask.instance_id)
        .where(*_timer_due(now))
        .group_by(WorkflowTask.instance_id, WorkflowTask.organisation_id)
        .subquery("due")
    )
    stmt = (
        select(due.c.instance_id, due.c.organisation_id)
        .where(due.c.turn <= limit)
        .order_by(due.c.turn, due.c.since, due.c.instance_id)
        .limit(limit)
    )
    return [(row.instance_id, row.organisation_id) for row in db.execute(stmt)]


def due_timers_depth(db: Session, *, now: datetime) -> tuple[int, Optional[datetime]]:
    """How many instances that queue holds, and since when its first timer is
    due. Over every organisation, as due_timers."""
    stmt = (
        select(func.count(WorkflowTask.instance_id.distinct()), func.min(WorkflowTask.timer_at))
        .join(WorkflowInstance, WorkflowInstance.id == WorkflowTask.instance_id)
        .where(*_timer_due(now))
    )
    return tuple(db.execute(stmt).one())


def postpone_timers(db: Session, instance_id: int, organisation_id: int, *, now: datetime, until: datetime) -> None:
    """Has the job look at the instance's due timers again only at `until`.
    The caller holds the instance's lock."""
    db.execute(
        update(WorkflowTask)
        .where(
            WorkflowTask.instance_id == instance_id, WorkflowTask.organisation_id == organisation_id,
            WorkflowTask.status == "open", WorkflowTask.timer_at <= now,
        )
        .values(timer_at=until)
        .execution_options(synchronize_session=False)
    )


def open_form_tasks(db: Session, answer_submission_id: int, organisation_id: int) -> list[WorkflowTask]:
    """The open tasks that this response answers: one at most (service.answer)."""
    stmt = select(WorkflowTask).where(
        WorkflowTask.answer_submission_id == answer_submission_id, WorkflowTask.organisation_id == organisation_id,
        WorkflowTask.kind == "form", WorkflowTask.status == "open",
    )
    return list(db.scalars(stmt))


def is_answering(db: Session, form_id: int, employee_id: int, organisation_id: int) -> bool:
    """A workflow asks this employee to fill in this form, and they have begun
    and not sent it yet."""
    stmt = (
        select(WorkflowTask.id)
        .join(WorkflowInstance, WorkflowInstance.id == WorkflowTask.instance_id)
        .join(Submission, Submission.id == WorkflowTask.answer_submission_id)
        .where(
            WorkflowTask.organisation_id == organisation_id, WorkflowTask.kind == "form",
            WorkflowTask.status == "open", WorkflowTask.assignee_id == employee_id,
            WorkflowInstance.status == "waiting", WorkflowInstance.round == WorkflowTask.round,
            Submission.form_id == form_id, Submission.user_id == employee_id, Submission.status == "in_progress",
        )
        .limit(1)
    )
    return db.scalar(stmt) is not None


def is_tied_by_form_step(db: Session, form_id: int, organisation_id: int) -> bool:
    """A form step ties a response of this form to another: a workflow about it
    asked for a form, or it is what somebody sent in such a step. Not once
    retention has been at the one, or has parted the two."""
    of_this = (Submission.form_id == form_id, Submission.organisation_id == organisation_id)
    about = (
        select(WorkflowTask.id)
        .join(WorkflowInstance, WorkflowInstance.id == WorkflowTask.instance_id)
        .join(Submission, Submission.id == WorkflowInstance.submission_id)
        .where(
            WorkflowTask.organisation_id == organisation_id, WorkflowTask.kind == "form", *of_this,
            Submission.anonymised_at.is_(None),
        )
    )
    answering = (
        select(WorkflowTask.id)
        .join(Submission, Submission.id == WorkflowTask.answer_submission_id)
        .where(WorkflowTask.organisation_id == organisation_id, *of_this)
    )
    return any(db.scalar(stmt.limit(1)) is not None for stmt in (about, answering))


def is_senders(task: WorkflowTask) -> bool:
    """The workflow gave it to whoever sent the response, and nobody has moved
    it since. (Anyone else's task can be the sender's too, by their role or by
    an admin's choice.)"""
    trace = task.trace or {}
    return task.kind == "revision" or (trace.get("kind") == "requester" and not trace.get("reassigned"))


def _is_senders() -> Any:
    """is_senders, for a filter."""
    trace = WorkflowTask.trace
    return or_(
        WorkflowTask.kind == "revision",
        and_(trace["kind"].as_string() == "requester", trace["reassigned"].as_string().is_(None)),
    )


def has_approval(db: Session, submission_id: int, organisation_id: int) -> bool:
    """Somebody is asked to approve this response, or has decided on it. The
    caller holds the response's lock, without which nobody is asked."""
    stmt = (
        select(WorkflowTask.id)
        .join(WorkflowInstance, WorkflowInstance.id == WorkflowTask.instance_id)
        .where(
            WorkflowInstance.submission_id == submission_id, WorkflowTask.organisation_id == organisation_id,
            WorkflowTask.kind == "approval", WorkflowTask.status != "cancelled",
        )
        .limit(1)
    )
    return db.scalar(stmt) is not None


# --- for whoever sent the response -------------------------------------------------


@dataclass(frozen=True)
class SenderDecision:
    """What the workflows made of a response, as its sender may know it."""
    status: Literal["pending", "approved", "rejected"]
    # rejected: what the approval that rejected it wrote
    reason: Optional[str] = None
    decided_at: Optional[datetime] = None
    # an unfinished run of a workflow with an approval holds it
    by_workflow_pending: bool = False


def sender_may_read(decided_at: Optional[datetime]) -> bool:
    """A reason given then was written knowing that the sender reads it."""
    return decided_at is not None and decided_at >= FormsEnv.SENDER_READS_REASONS_FROM


def rejection_reason(decisions: Optional[dict[str, Any]]) -> Optional[str]:
    """For the sender: the comment of the approval that rejected it, the last
    one if several did (WorkflowInstance.decisions). Never that of one that
    didn't, nor one written before senders could read it."""
    rejected = [d for d in (decisions or {}).values() if d.get("outcome") == "rejected"]
    last = max(rejected, key=lambda d: d.get("at") or "", default=None)
    if last is None or not last.get("at") or not sender_may_read(datetime.fromisoformat(last["at"])):
        return None
    return last.get("comment") or None


def sender_decisions(db: Session, organisation_id: int, submission_ids: Iterable[int]) -> dict[int, SenderDecision]:
    """What came of these responses in their workflows, by response id, with
    one query. A response is missing when no workflow has anything to say.

    A run counts by how it went: unfinished, with an approval in it, it is
    pending; finished, it is what its end says, unless another workflow started
    it, which then goes on. One that ended as "completed", failed or was
    cancelled says nothing. With several, pending goes before rejected and
    rejected before approved, and of the same the last one to finish counts.

    `status`, `reason` and `decided_at` are for the sender alone, and for
    nobody on an anonymous response: the caller checks both.
    `by_workflow_pending` may be told to whoever reviews the response."""
    wanted = sorted(set(submission_ids))
    if not wanted:
        return {}
    stmt = (
        select(
            WorkflowInstance.submission_id, WorkflowInstance.status, WorkflowInstance.outcome,
            WorkflowInstance.finished_at, WorkflowInstance.decisions,
        )
        .join(WorkflowVersion, WorkflowVersion.id == WorkflowInstance.version_id)
        .where(
            WorkflowInstance.organisation_id == organisation_id, WorkflowInstance.submission_id.in_(wanted),
            or_(
                and_(
                    WorkflowInstance.status.in_(("running", "waiting")),
                    WorkflowVersion.document.contains({"nodes": [{"type": "approval"}]}),
                ),
                and_(
                    WorkflowInstance.status == "completed", WorkflowInstance.outcome.in_(("approved", "rejected")),
                    WorkflowInstance.parent_id.is_(None),
                ),
            ),
        )
        .order_by(WorkflowInstance.finished_at, WorkflowInstance.id)
    )
    weight = {"approved": 0, "rejected": 1, "pending": 2}
    found: dict[int, SenderDecision] = {}
    for run in db.execute(stmt).all():
        if run.status != "completed":
            decision = SenderDecision("pending", by_workflow_pending=True)
        else:
            reason = rejection_reason(run.decisions) if run.outcome == "rejected" else None
            decision = SenderDecision(run.outcome, reason, run.finished_at)
        before = found.get(run.submission_id)
        if before is None or weight[decision.status] >= weight[before.status]:
            found[run.submission_id] = decision
    return found


# --- for people ------------------------------------------------------------------


def get_task(db: Session, task_id: int, organisation_id: int) -> Optional[WorkflowTask]:
    stmt = select(WorkflowTask).where(WorkflowTask.id == task_id, WorkflowTask.organisation_id == organisation_id)
    return db.execute(stmt).scalar_one_or_none()


def instance_tasks(db: Session, instance_id: int, organisation_id: int) -> list[WorkflowTask]:
    """Everything the workflow asked anyone, oldest first."""
    stmt = (
        select(WorkflowTask)
        .where(WorkflowTask.instance_id == instance_id, WorkflowTask.organisation_id == organisation_id)
        .order_by(WorkflowTask.round, WorkflowTask.position)
    )
    return list(db.scalars(stmt))


def submission_tasks(
    db: Session, submission_id: int, organisation_id: int
) -> list[tuple[WorkflowTask, WorkflowInstance]]:
    """Everything workflows asked anyone about a response, each with its
    instance. All three must be the organisation's."""
    stmt = (
        select(WorkflowTask, WorkflowInstance)
        .join(WorkflowInstance, WorkflowInstance.id == WorkflowTask.instance_id)
        .join(Submission, Submission.id == WorkflowInstance.submission_id)
        .where(
            Submission.id == submission_id, Submission.organisation_id == organisation_id,
            WorkflowInstance.organisation_id == organisation_id, WorkflowTask.organisation_id == organisation_id,
        )
        .order_by(WorkflowTask.id)
    )
    return [(task, instance) for task, instance in db.execute(stmt).all()]


def _open_for(employee: EmployeePrincipal) -> Any:
    """Waiting for this person: theirs, or untaken and for their role in
    their unit, but then never the approval of a response they sent."""
    mine = WorkflowTask.assignee_id == employee.id
    if employee.role_id is not None and employee.unit_id is not None:
        mine = or_(mine, and_(
            WorkflowTask.assignee_id.is_(None), WorkflowTask.role_id == employee.role_id,
            WorkflowTask.unit_id == employee.unit_id,
            or_(WorkflowTask.kind != "approval", WorkflowInstance.requester_id.is_distinct_from(employee.id)),
        ))
    return and_(WorkflowTask.status == "open", mine)


def list_tasks(
    db: Session, employee: EmployeePrincipal, *, everyone: bool, done: bool, limit: int, offset: int,
    kept: Optional[Any] = None,
) -> tuple[list[Row], int]:
    """A page of tasks and how many there are, each as (WorkflowTask,
    WorkflowInstance, workflow_name, form_name, type, settings): the form's
    last two say whether it's anonymous (behaviour.is_anonymous reads the row
    like a form). Open ones, longest waiting first, or (`done`) those decided,
    the last first. `everyone`: the whole organisation's. None is about a
    response in `kept` (submissions.service.kept_from_subject), and their own
    are never about themselves, but for what the workflow asks a sender."""
    where = [WorkflowTask.organisation_id == employee.organisation_id]
    if kept is not None:
        where.append(or_(WorkflowInstance.submission_id.is_(None), WorkflowInstance.submission_id.not_in(kept)))
    if not everyone:
        where.append(or_(Submission.subject_employee_id.is_distinct_from(employee.id), _is_senders()))
    if done:
        where.append(WorkflowTask.status == "done")
        if not everyone:
            where.append(WorkflowTask.decided_by == employee.id)
        order = (WorkflowTask.decided_at.desc(), WorkflowTask.id.desc())
    else:
        where.append(WorkflowTask.status == "open" if everyone else _open_for(employee))
        order = (WorkflowTask.opened_at, WorkflowTask.id)
    stmt = (
        select(
            WorkflowTask, WorkflowInstance, Workflow.name.label("workflow_name"), Form.name.label("form_name"),
            Form.type, Form.settings,
        )
        .join(WorkflowInstance, WorkflowInstance.id == WorkflowTask.instance_id)
        .join(Workflow, Workflow.id == WorkflowInstance.workflow_id)
        .outerjoin(Submission, Submission.id == WorkflowInstance.submission_id)
        .outerjoin(Form, Form.id == Submission.form_id)
        .where(*where)
    )
    count = (
        select(func.count()).select_from(WorkflowTask)
        .join(WorkflowInstance, WorkflowInstance.id == WorkflowTask.instance_id)
        .outerjoin(Submission, Submission.id == WorkflowInstance.submission_id)
        .where(*where)
    )
    rows = db.execute(stmt.order_by(*order).limit(limit).offset(offset)).all()
    return list(rows), db.scalar(count) or 0


def workflow_name(db: Session, workflow_id: int, organisation_id: int) -> str:
    stmt = select(Workflow.name).where(Workflow.id == workflow_id, Workflow.organisation_id == organisation_id)
    return db.scalar(stmt) or ""
