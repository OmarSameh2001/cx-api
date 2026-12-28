from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, defer, selectinload

from modules.organisations.model import Organisation

from .model import Workflow, WorkflowInstance, WorkflowVersion


def lock_workflow(db: Session, workflow_id: int, organisation_id: int) -> None:
    """Holds the workflow until the transaction ends, so two saves of its
    draft take turns: the second compares its If-Match with what the first
    saved. Call it before loading the workflow."""
    db.execute(
        select(Workflow.id)
        .where(Workflow.id == workflow_id, Workflow.organisation_id == organisation_id)
        .with_for_update()
    )


def get_workflow(db: Session, workflow_id: int, organisation_id: int) -> Optional[Workflow]:
    stmt = (
        select(Workflow)
        .where(Workflow.id == workflow_id, Workflow.organisation_id == organisation_id)
        .options(selectinload(Workflow.current_version))
    )
    return db.execute(stmt).scalar_one_or_none()


def list_workflows(
    db: Session, organisation_id: int, *, status: Optional[str] = None, q: Optional[str] = None,
    limit: int = 50, offset: int = 0,
) -> tuple[list[Workflow], int]:
    """A page of them, last changed first, and how many there are in all.
    Without their documents, which can be large."""
    where = [Workflow.organisation_id == organisation_id]
    if status is not None:
        where.append(Workflow.status == status)
    if q:
        where.append(Workflow.name.icontains(q, autoescape=True))
    total = db.scalar(select(func.count()).select_from(Workflow).where(*where)) or 0
    stmt = (
        select(Workflow)
        .where(*where)
        .options(defer(Workflow.draft), selectinload(Workflow.current_version).defer(WorkflowVersion.document))
        .order_by(Workflow.updated_at.desc(), Workflow.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(db.scalars(stmt)), total


def add_workflow(db: Session, workflow: Workflow) -> Workflow:
    db.add(workflow)
    db.flush()
    return workflow


# --- versions --------------------------------------------------------------------


def add_version(db: Session, workflow: Workflow, *, document: dict, published_by: Optional[int]) -> WorkflowVersion:
    """Publishes `document` as the workflow's next version and makes it
    current. Flushes, doesn't commit. The caller holds the workflow's lock,
    so two publishes can't take the same number."""
    last = db.scalar(select(func.max(WorkflowVersion.number)).where(WorkflowVersion.workflow_id == workflow.id))
    version = WorkflowVersion(
        workflow_id=workflow.id, number=(last or 0) + 1, document=document, published_by=published_by
    )
    db.add(version)
    db.flush()
    workflow.current_version = version
    workflow.current_version_id = version.id
    return version


def _versions_of(workflow_id: int, organisation_id: int):
    return (
        select(WorkflowVersion)
        .join(Workflow, Workflow.id == WorkflowVersion.workflow_id)
        .where(Workflow.id == workflow_id, Workflow.organisation_id == organisation_id)
    )


def list_versions(db: Session, workflow_id: int, organisation_id: int) -> list[WorkflowVersion]:
    """Newest first, without their documents."""
    stmt = _versions_of(workflow_id, organisation_id).options(defer(WorkflowVersion.document))
    return list(db.scalars(stmt.order_by(WorkflowVersion.number.desc())))


def get_version(db: Session, workflow_id: int, number: int, organisation_id: int) -> Optional[WorkflowVersion]:
    stmt = _versions_of(workflow_id, organisation_id).where(WorkflowVersion.number == number)
    return db.execute(stmt).scalar_one_or_none()


# --- what runs -------------------------------------------------------------------


def live_versions(db: Session, organisation_id: int) -> list[tuple[Workflow, WorkflowVersion]]:
    """The organisation's live workflows, each with the version that runs."""
    stmt = (
        select(Workflow, WorkflowVersion)
        .join(WorkflowVersion, WorkflowVersion.id == Workflow.current_version_id)
        .where(Workflow.organisation_id == organisation_id, Workflow.status == "live")
        # triggers read the published document, never the draft
        .options(defer(Workflow.draft))
        .order_by(Workflow.id)
    )
    return [(workflow, version) for workflow, version in db.execute(stmt).all()]


def live_ids(db: Session, ids: Iterable[int], organisation_id: int) -> set[int]:
    """Which of `ids` are live workflows of the organisation."""
    wanted = list(ids)
    if not wanted:
        return set()
    return set(db.scalars(
        select(Workflow.id).where(
            Workflow.organisation_id == organisation_id, Workflow.status == "live", Workflow.id.in_(wanted)
        )
    ))


def names_in_organisation(db: Session, ids: Iterable[int], organisation_id: int) -> dict[int, str]:
    """The names of those among these workflows that the organisation has,
    whatever their status."""
    wanted = list(ids)
    if not wanted:
        return {}
    stmt = select(Workflow.id, Workflow.name).where(
        Workflow.id.in_(wanted), Workflow.organisation_id == organisation_id
    )
    return {row.id: row.name for row in db.execute(stmt).all()}


# --- instances -------------------------------------------------------------------


# The caller's transaction gives up on a lock after 5 seconds, which is retried
# like any error. One whose process has frozen is ended by the server after
# 30: its locks would otherwise outlive its lease.
_LIMITS = select(
    func.set_config("lock_timeout", "5s", True),
    func.set_config("idle_in_transaction_session_timeout", "30s", True),
)


def limit_waits(db: Session) -> None:
    """Call it first in every transaction that locks a response or an
    instance: like SET LOCAL, it ends with the transaction."""
    db.execute(_LIMITS)


def add_instance(db: Session, **values: Any) -> Optional[WorkflowInstance]:
    """A new instance; None when the response already has one of this
    workflow, also if another process is adding it right now. No commit."""
    stmt = (
        insert(WorkflowInstance)
        .values(**values)
        .on_conflict_do_nothing(index_elements=["workflow_id", "submission_id"])
        .returning(WorkflowInstance)
    )
    return db.scalars(stmt).one_or_none()


def subscribed(organisation_id: Any, now: datetime) -> Any:
    """The organisation of this column may still work: the condition for
    subscriptions.policy.is_expired, whose day is UTC's too. What an ended one
    has waiting stays as it is, and goes on once it has renewed."""
    return ~(
        select(Organisation.id)
        .where(
            Organisation.id == organisation_id,
            Organisation.subscription_end < now.astimezone(timezone.utc).date(),
        )
        .exists()
    )


def _due(now: datetime) -> tuple[Any, ...]:
    return (
        WorkflowInstance.status == "running", WorkflowInstance.available_at <= now,
        subscribed(WorkflowInstance.organisation_id, now),
    )


def due_instances(db: Session, *, now: datetime, limit: int) -> list[tuple[int, int]]:
    """The queue, as (instance id, organisation id). The organisations take
    turns, each with its longest due first, so the backlog of one doesn't hold
    up the others. Over every organisation: the caller passes a system session."""
    due = (
        select(
            WorkflowInstance.id, WorkflowInstance.organisation_id, WorkflowInstance.available_at,
            func.row_number().over(
                partition_by=WorkflowInstance.organisation_id,
                order_by=(WorkflowInstance.available_at, WorkflowInstance.id),
            ).label("turn"),
        )
        .where(*_due(now))
        .subquery("due")
    )
    stmt = (
        select(due.c.id, due.c.organisation_id)
        .where(due.c.turn <= limit)  # Postgres stops counting an organisation's there
        .order_by(due.c.turn, due.c.available_at, due.c.id)
        .limit(limit)
    )
    return [(row.id, row.organisation_id) for row in db.execute(stmt)]


def due_depth(db: Session, *, now: datetime) -> tuple[int, Optional[datetime]]:
    """How long that queue is, and since when its first one is due. Over every
    organisation, as due_instances."""
    stmt = select(func.count(), func.min(WorkflowInstance.available_at)).where(*_due(now))
    return tuple(db.execute(stmt).one())


def _running(instance_id: int, organisation_id: int):
    return (
        select(WorkflowInstance)
        .where(
            WorkflowInstance.id == instance_id, WorkflowInstance.organisation_id == organisation_id,
            WorkflowInstance.status == "running",
        )
        .execution_options(populate_existing=True)
    )


def lock_due_instance(
    db: Session, instance_id: int, organisation_id: int, *, now: datetime
) -> Optional[WorkflowInstance]:
    """The instance, locked, unless its next step isn't due (which is also how
    one that a worker has taken looks) or somebody holds it right now."""
    stmt = _running(instance_id, organisation_id).where(WorkflowInstance.available_at <= now)
    return db.execute(stmt.with_for_update(skip_locked=True)).scalar_one_or_none()


def lock_claimed_instance(
    db: Session, instance_id: int, organisation_id: int, *, step_number: int, attempt: int
) -> Optional[WorkflowInstance]:
    """The instance, locked, if this attempt at this step is still the last
    one. It waits for whoever holds the row: that only takes a moment, and
    skipping it would cost the attempt."""
    stmt = _running(instance_id, organisation_id).where(
        WorkflowInstance.step_number == step_number, WorkflowInstance.attempts == attempt
    )
    return db.execute(stmt.with_for_update()).scalar_one_or_none()


def lock_waiting_instance(db: Session, instance_id: int, organisation_id: int) -> Optional[WorkflowInstance]:
    """The instance, locked, for the deadline job: None unless it waits, or
    when somebody holds it right now. Lock its response first."""
    stmt = (
        select(WorkflowInstance)
        .where(
            WorkflowInstance.id == instance_id, WorkflowInstance.organisation_id == organisation_id,
            WorkflowInstance.status == "waiting",
        )
        .execution_options(populate_existing=True)
    )
    return db.execute(stmt.with_for_update(skip_locked=True)).scalar_one_or_none()


def get_instance(db: Session, instance_id: int, organisation_id: int) -> Optional[WorkflowInstance]:
    stmt = select(WorkflowInstance).where(
        WorkflowInstance.id == instance_id, WorkflowInstance.organisation_id == organisation_id
    )
    return db.execute(stmt).scalar_one_or_none()


def lock_instance(db: Session, instance_id: int, organisation_id: int) -> Optional[WorkflowInstance]:
    """The instance, locked, whatever its status, for a request that changes
    its tasks. Lock its response first, as the engine does."""
    stmt = (
        select(WorkflowInstance)
        .where(WorkflowInstance.id == instance_id, WorkflowInstance.organisation_id == organisation_id)
        .execution_options(populate_existing=True)
    )
    return db.execute(stmt.with_for_update()).scalar_one_or_none()
