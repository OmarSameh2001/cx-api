from datetime import datetime
from typing import Any, Iterable, Optional

from sqlalchemy import Row, and_, func, or_, select, update
from sqlalchemy.orm import Session

from modules.auth.dto import EmployeePrincipal
from modules.forms.model import Form
from modules.submissions.model import Submission
from modules.workflows.model import Workflow, WorkflowInstance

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
        .values(status="cancelled")
        .execution_options(synchronize_session=False)
    )


def _timer_due(now: datetime) -> tuple[Any, ...]:
    return (
        WorkflowTask.status == "open", WorkflowTask.timer_at <= now,
        WorkflowInstance.status == "waiting", WorkflowInstance.round == WorkflowTask.round,
    )


def due_timers(db: Session, *, now: datetime, limit: int) -> list[tuple[int, int]]:
    """The deadline job's queue: the instances with a reminder or a deadline
    that has come, as (instance id, organisation id), longest due first. Over
    every organisation: the caller passes a system session."""
    stmt = (
        select(WorkflowTask.instance_id, WorkflowTask.organisation_id)
        .join(WorkflowInstance, WorkflowInstance.id == WorkflowTask.instance_id)
        .where(*_timer_due(now))
        .group_by(WorkflowTask.instance_id, WorkflowTask.organisation_id)
        .order_by(func.min(WorkflowTask.timer_at), WorkflowTask.instance_id)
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
    their unit. Never the approval of a response they sent."""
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
) -> tuple[list[Row], int]:
    """A page of tasks and how many there are, each as (WorkflowTask,
    WorkflowInstance, workflow_name, form_name, type, settings): the form's
    last two say whether it's anonymous (behaviour.is_anonymous reads the row
    like a form). Open ones, longest waiting first, or (`done`) those decided,
    the last first. `everyone`: the whole organisation's."""
    where = [WorkflowTask.organisation_id == employee.organisation_id]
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
        .join(WorkflowInstance, WorkflowInstance.id == WorkflowTask.instance_id).where(*where)
    )
    rows = db.execute(stmt.order_by(*order).limit(limit).offset(offset)).all()
    return list(rows), db.scalar(count) or 0


def workflow_name(db: Session, workflow_id: int, organisation_id: int) -> str:
    stmt = select(Workflow.name).where(Workflow.id == workflow_id, Workflow.organisation_id == organisation_id)
    return db.scalar(stmt) or ""
