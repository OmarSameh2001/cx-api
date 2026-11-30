from datetime import datetime
from typing import Optional

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from .model import FormCustomerAssignment as A


def get(db: Session, assignment_id: int) -> Optional[A]:
    return db.get(A, assignment_id)


def for_form_and_customers(db: Session, *, form_id: int, customer_ids: list[int]) -> dict[int, A]:
    if not customer_ids:
        return {}
    rows = db.execute(
        select(A).where(A.form_id == form_id, A.customer_id.in_(customer_ids))
    ).scalars().all()
    return {r.customer_id: r for r in rows}


def find(db: Session, *, form_id: int, customer_id: int) -> Optional[A]:
    return db.execute(
        select(A).where(A.form_id == form_id, A.customer_id == customer_id)
    ).scalar_one_or_none()


def lock_by_ids(db: Session, *, organisation_id: int, form_id: int, assignment_ids: list[int]) -> list[A]:
    """These assignments of the form, locked: two people inviting the same
    customers at once email them once."""
    return list(db.execute(
        select(A)
        .where(A.organisation_id == organisation_id, A.form_id == form_id, A.id.in_(assignment_ids))
        .order_by(A.id)
        .options(selectinload(A.customer))
        .with_for_update(of=A)
    ).scalars().all())


def lock_to_invite(
    db: Session, *, organisation_id: int, form_id: int, emailed_before: datetime, limit: int
) -> list[A]:
    """Unanswered assignments of the form due an email: never emailed, last
    emailed before `emailed_before`, or whose email failed. Locked."""
    return list(db.execute(
        select(A)
        .where(
            A.organisation_id == organisation_id, A.form_id == form_id, A.answered_at.is_(None),
            or_(A.email_queued_at.is_(None), A.email_queued_at < emailed_before, A.email_status == "failed"),
        )
        .order_by(A.id)
        .limit(limit)
        .options(selectinload(A.customer))
        .with_for_update(of=A)
    ).scalars().all())


def by_delivery(db: Session, *, organisation_id: int, delivery_id: int) -> Optional[A]:
    return db.execute(
        select(A).where(A.email_delivery_id == delivery_id, A.organisation_id == organisation_id)
    ).scalar_one_or_none()


def _status_filter(stmt, status: Optional[str], now: datetime):
    if status == "answered":
        return stmt.where(A.answered_at.is_not(None))
    if status == "pending":
        return stmt.where(A.answered_at.is_(None))
    if status == "overdue":
        return stmt.where(A.answered_at.is_(None), A.due_at.is_not(None), A.due_at < now)
    return stmt


def list_for_form(
    db: Session, *, organisation_id: int, form_id: int, status: Optional[str], now: datetime,
    limit: int, offset: int,
) -> tuple[list[A], int]:
    base = select(A).where(A.organisation_id == organisation_id, A.form_id == form_id)
    base = _status_filter(base, status, now)
    total = db.execute(select(func.count()).select_from(base.subquery())).scalar_one()
    rows = db.execute(
        base.options(selectinload(A.customer), selectinload(A.form))
        .order_by(A.assigned_at.desc(), A.id.desc()).limit(limit).offset(offset)
    ).scalars().all()
    return list(rows), total


def list_for_customer(
    db: Session, *, organisation_id: int, customer_id: int, limit: int, offset: int
) -> tuple[list[A], int]:
    base = select(A).where(A.organisation_id == organisation_id, A.customer_id == customer_id)
    total = db.execute(select(func.count()).select_from(base.subquery())).scalar_one()
    rows = db.execute(
        base.options(selectinload(A.customer), selectinload(A.form))
        .order_by(A.assigned_at.desc(), A.id.desc()).limit(limit).offset(offset)
    ).scalars().all()
    return list(rows), total


def add(db: Session, rows: list[A]) -> None:
    db.add_all(rows)
    db.flush()


def delete(db: Session, assignment: A) -> None:
    db.delete(assignment)
