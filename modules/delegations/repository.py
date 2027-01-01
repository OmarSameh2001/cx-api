from datetime import datetime
from typing import Any, Iterable, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from modules.employees.model import Employee

from .model import TaskDelegation


def add(db: Session, delegation: TaskDelegation) -> TaskDelegation:
    db.add(delegation)
    db.flush()
    return delegation


def lock_employee(db: Session, employee_id: int, organisation_id: int) -> None:
    """Holds the employee until the transaction ends, so two delegations of
    theirs take turns and the second sees the first."""
    db.execute(
        select(Employee.id)
        .where(Employee.id == employee_id, Employee.organisation_id == organisation_id)
        .with_for_update(key_share=True)
    )


def is_over(now: datetime) -> Any:
    """Its time has passed, or somebody ended it."""
    return or_(TaskDelegation.ended_at.is_not(None), TaskDelegation.ends_at <= now)


def get(db: Session, delegation_id: int, organisation_id: int, *, lock: bool = False) -> Optional[TaskDelegation]:
    stmt = select(TaskDelegation).where(
        TaskDelegation.id == delegation_id, TaskDelegation.organisation_id == organisation_id
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return db.execute(stmt).scalar_one_or_none()


def list_delegations(
    db: Session, organisation_id: int, *, employee_id: Optional[int], ended: bool, now: datetime, limit: int,
    offset: int,
) -> tuple[list[TaskDelegation], int]:
    """A page and how many there are: those of the employee or to them, or
    with None the whole organisation's. The ones that are over, last first, or
    the others, next first."""
    where = [TaskDelegation.organisation_id == organisation_id, is_over(now) if ended else ~is_over(now)]
    if employee_id is not None:
        where.append(or_(TaskDelegation.employee_id == employee_id, TaskDelegation.delegate_id == employee_id))
    order = (
        (func.coalesce(TaskDelegation.ended_at, TaskDelegation.ends_at).desc(), TaskDelegation.id.desc()) if ended
        else (TaskDelegation.starts_at, TaskDelegation.id)
    )
    stmt = select(TaskDelegation).where(*where).order_by(*order).limit(limit).offset(offset)
    total = db.scalar(select(func.count()).select_from(TaskDelegation).where(*where)) or 0
    return list(db.scalars(stmt)), total


def at_the_same_time(
    db: Session, employee_id: int, organisation_id: int, *, starts_at: datetime, ends_at: datetime,
) -> list[TaskDelegation]:
    """The employee's delegations that hold at some moment of this time."""
    stmt = select(TaskDelegation).where(
        TaskDelegation.organisation_id == organisation_id, TaskDelegation.employee_id == employee_id,
        TaskDelegation.ended_at.is_(None), TaskDelegation.starts_at < ends_at, TaskDelegation.ends_at > starts_at,
    )
    return list(db.scalars(stmt))


def in_force(
    db: Session, employee_ids: Iterable[int], organisation_id: int, *, workflow_id: int, now: datetime,
) -> dict[int, TaskDelegation]:
    """Who gets the tasks of this workflow instead of these employees now, by
    employee. One each, as two of them never hold for the same workflow."""
    wanted = sorted(set(employee_ids))
    if not wanted:
        return {}
    stmt = select(TaskDelegation).where(
        TaskDelegation.organisation_id == organisation_id, TaskDelegation.employee_id.in_(wanted),
        TaskDelegation.starts_at <= now, ~is_over(now),
    ).order_by(TaskDelegation.id)
    return {d.employee_id: d for d in db.scalars(stmt) if d.workflow_ids is None or workflow_id in d.workflow_ids}


def still_held(db: Session, ids: Iterable[int], organisation_id: int, *, now: datetime) -> set[int]:
    """Which of these aren't over yet. One that is gone is."""
    wanted = sorted(set(ids))
    if not wanted:
        return set()
    stmt = select(TaskDelegation.id).where(
        TaskDelegation.organisation_id == organisation_id, TaskDelegation.id.in_(wanted), ~is_over(now),
    )
    return set(db.scalars(stmt))
