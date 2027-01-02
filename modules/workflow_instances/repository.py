from datetime import datetime
from typing import Any, Optional

from sqlalchemy import Row, String, and_, case, cast, func, literal, or_, select
from sqlalchemy.orm import Session

from modules.audit.model import AuditEvent
from modules.employees.model import Employee
from modules.forms.model import Form
from modules.submissions.model import Submission
from modules.workflow_tasks.model import WorkflowTask
from modules.workflows.model import Workflow, WorkflowInstance

# those somebody can still stop
UNFINISHED = ("running", "waiting", "failed")
# of a run's way, how much is read
MAX_STEPS = 1000


def _runs(organisation_id: int, *more: Any) -> Any:
    """Each as (WorkflowInstance, workflow_name, form_name, type, settings) and
    `more`: the form's last two say whether it's anonymous (behaviour.is_anonymous
    reads the row like a form)."""
    return (
        select(
            WorkflowInstance, Workflow.name.label("workflow_name"), Form.name.label("form_name"), Form.type,
            Form.settings, *more,
        )
        .join(Workflow, Workflow.id == WorkflowInstance.workflow_id)
        .outerjoin(Submission, Submission.id == WorkflowInstance.submission_id)
        .outerjoin(Form, Form.id == Submission.form_id)
        .where(WorkflowInstance.organisation_id == organisation_id)
    )


def get_run(db: Session, instance_id: int, organisation_id: int) -> Optional[Row]:
    return db.execute(_runs(organisation_id).where(WorkflowInstance.id == instance_id)).one_or_none()


def _page(db: Session, stmt: Any, *, kept: Optional[Any], limit: int, offset: int) -> tuple[list[Row], int]:
    """None is about a response in `kept` (submissions.service.kept_from_subject).
    Last changed first, as far as that is told (service._summary): where it is
    only the day, its place among the others would tell the time."""
    if kept is not None:
        stmt = stmt.where(or_(WorkflowInstance.submission_id.is_(None), WorkflowInstance.submission_id.not_in(kept)))
    total = db.scalar(select(func.count()).select_from(stmt.with_only_columns(WorkflowInstance.id).subquery())) or 0
    changed = case(
        (_step_may_be_told(), WorkflowInstance.updated_at),
        else_=func.date_trunc("day", WorkflowInstance.updated_at),
    )
    page = stmt.order_by(changed.desc(), WorkflowInstance.id.desc()).limit(limit).offset(offset)
    return list(db.execute(page).all()), total


def list_runs(
    db: Session, organisation_id: int, *, status: Optional[str], workflow_id: Optional[int], kept: Optional[Any],
    limit: int, offset: int, only_ids: Optional[list[int]] = None,
) -> tuple[list[Row], int]:
    """A page of them, last changed first, and how many there are in all. One
    that another run started isn't among them where that could say who sent the
    response (service._summary leaves out the same), unless it failed."""
    stmt = _runs(organisation_id).where(may_be_listed())
    if status is not None:
        stmt = stmt.where(WorkflowInstance.status == status)
    if workflow_id is not None:
        stmt = stmt.where(WorkflowInstance.workflow_id == workflow_id)
    if only_ids is not None:
        stmt = stmt.where(WorkflowInstance.id.in_(only_ids))
    return _page(db, stmt, kept=kept, limit=limit, offset=offset)


def _somebody_can_act() -> Any:
    """An open task of its round has an active employee: whose it is, or for a
    role nobody has taken it for, one who holds that in the unit."""
    active = (Employee.organisation_id == WorkflowTask.organisation_id, Employee.is_active.is_(True))
    assignee = select(literal(1)).where(Employee.id == WorkflowTask.assignee_id, *active)
    holder = select(literal(1)).where(
        WorkflowTask.assignee_id.is_(None), Employee.role_id == WorkflowTask.role_id,
        Employee.unit_id == WorkflowTask.unit_id, *active,
    )
    return (
        select(literal(1))
        .where(
            WorkflowTask.instance_id == WorkflowInstance.id, WorkflowTask.round == WorkflowInstance.round,
            WorkflowTask.status == "open",
            or_(assignee.correlate(WorkflowTask).exists(), holder.correlate(WorkflowTask).exists()),
        )
        .correlate(WorkflowInstance)
        .exists()
    )


def _step_may_be_told() -> Any:
    """Not one of those whose people could say who sent the response
    (workflows.context.hides_sender, in SQL)."""
    anonymous = func.coalesce(func.lower(cast(Form.settings["anonymous"].as_string(), String)), "false")
    named = and_(Form.id.is_not(None), or_(Form.type != "questionnaire", anonymous.not_in(("true", "1"))))
    return or_(WorkflowInstance.requester_id.is_(None), named)


def may_be_listed() -> Any:
    """Not one that another run started where that could say who sent the
    response, unless it failed: then somebody has to see it."""
    return or_(WorkflowInstance.parent_id.is_(None), WorkflowInstance.status == "failed", _step_may_be_told())


def list_stuck(
    db: Session, organisation_id: int, *, late_before: datetime, kept: Optional[Any], limit: int, offset: int,
) -> tuple[list[Row], int]:
    """As list_runs, those that won't go on by themselves, each with its
    `reason` (dto.StuckInstance). That nobody is there to act isn't told where
    it could say who sent the response."""
    failed = WorkflowInstance.status == "failed"
    late = or_(
        and_(WorkflowInstance.status == "running", WorkflowInstance.available_at < late_before),
        and_(WorkflowInstance.status == "waiting", WorkflowInstance.wake_at < late_before),
    )
    nobody = and_(
        WorkflowInstance.status == "waiting", WorkflowInstance.round.is_not(None), ~_somebody_can_act(),
        _step_may_be_told(),
    )
    reason = case((failed, "failed"), (late, "late"), else_="nobody").label("reason")
    stmt = _runs(organisation_id, reason).where(or_(failed, late, nobody), may_be_listed())
    return _page(db, stmt, kept=kept, limit=limit, offset=offset)


def children(db: Session, instance_id: int, organisation_id: int) -> list[Row]:
    stmt = (
        select(WorkflowInstance.id, Workflow.name.label("workflow_name"), WorkflowInstance.status, WorkflowInstance.outcome)
        .join(Workflow, Workflow.id == WorkflowInstance.workflow_id)
        .where(WorkflowInstance.parent_id == instance_id, WorkflowInstance.organisation_id == organisation_id)
        .order_by(WorkflowInstance.id)
    )
    return list(db.execute(stmt).all())


def open_tasks(db: Session, instance_id: int, organisation_id: int) -> int:
    stmt = select(func.count()).select_from(WorkflowTask).where(
        WorkflowTask.instance_id == instance_id, WorkflowTask.organisation_id == organisation_id,
        WorkflowTask.status == "open",
    )
    return db.scalar(stmt) or 0


def lock_unfinished_below(db: Session, instance_id: int, organisation_id: int) -> list[WorkflowInstance]:
    """What it started, and they started in turn, that hasn't ended, locked.
    The caller holds their response, so nothing starts or ends meanwhile."""
    found: list[WorkflowInstance] = []
    level = [instance_id]
    while level:
        stmt = (
            select(WorkflowInstance)
            .where(
                WorkflowInstance.parent_id.in_(level), WorkflowInstance.organisation_id == organisation_id,
                WorkflowInstance.status.in_(UNFINISHED),
            )
            .order_by(WorkflowInstance.id)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        below = list(db.scalars(stmt))
        found += below
        level = [i.id for i in below]
    return found


def steps_taken(db: Session, instance_id: int, organisation_id: int) -> list[AuditEvent]:
    """The audit log's entries of its steps, oldest first: the last MAX_STEPS."""
    stmt = (
        select(AuditEvent)
        .where(
            AuditEvent.organisation_id == organisation_id, AuditEvent.entity_type == "workflow_instance",
            AuditEvent.entity_id == instance_id, AuditEvent.action == "workflow.step",
        )
        .order_by(AuditEvent.id.desc()).limit(MAX_STEPS)
    )
    return list(db.scalars(stmt))[::-1]
