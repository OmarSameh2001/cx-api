from typing import Iterable, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session, defer, selectinload

from .model import Workflow, WorkflowVersion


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
