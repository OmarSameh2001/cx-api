from datetime import datetime
from typing import Optional

from sqlalchemy import func, select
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
