from typing import Optional

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .model import Customer


def get(db: Session, customer_id: int) -> Optional[Customer]:
    return db.get(Customer, customer_id)


def get_by_email(db: Session, *, organisation_id: int, email: str) -> Optional[Customer]:
    stmt = select(Customer).where(
        Customer.organisation_id == organisation_id,
        func.lower(Customer.email) == email.strip().lower(),
    )
    return db.execute(stmt).scalar_one_or_none()


def get_by_external_id(db: Session, *, organisation_id: int, external_id: str) -> Optional[Customer]:
    stmt = select(Customer).where(
        Customer.organisation_id == organisation_id, Customer.external_id == external_id
    )
    return db.execute(stmt).scalar_one_or_none()


def by_emails(db: Session, *, organisation_id: int, emails: list[str]) -> dict[str, Customer]:
    """The organisation's customers with these emails, by lowercased email."""
    wanted = sorted({e.strip().lower() for e in emails if e})
    if not wanted:
        return {}
    rows = db.execute(
        select(Customer).where(
            Customer.organisation_id == organisation_id, func.lower(Customer.email).in_(wanted)
        )
    ).scalars().all()
    return {r.email.lower(): r for r in rows}


def by_external_ids(db: Session, *, organisation_id: int, external_ids: list[str]) -> dict[str, Customer]:
    wanted = sorted({x for x in external_ids if x})
    if not wanted:
        return {}
    rows = db.execute(
        select(Customer).where(
            Customer.organisation_id == organisation_id, Customer.external_id.in_(wanted)
        )
    ).scalars().all()
    return {r.external_id: r for r in rows}


def ids_in_organisation(db: Session, *, organisation_id: int, customer_ids: list[int]) -> set[int]:
    if not customer_ids:
        return set()
    rows = db.execute(
        select(Customer.id).where(Customer.organisation_id == organisation_id, Customer.id.in_(customer_ids))
    ).scalars().all()
    return set(rows)


def create(
    db: Session,
    *,
    organisation_id: int,
    email: str,
    first_name: str,
    last_name: str,
    phone: Optional[str],
    external_id: Optional[str] = None,
) -> Customer:
    customer = Customer(
        organisation_id=organisation_id,
        email=email.strip().lower(),
        first_name=first_name.strip(),
        last_name=last_name.strip(),
        phone=phone.strip() if phone else None,
        external_id=external_id.strip() if external_id else None,
    )
    # in a savepoint: if the same email was just added by another request,
    # only this insert is undone, not the caller's transaction
    with db.begin_nested():
        db.add(customer)
        db.flush()  # assigns the id
    return customer


def update(db: Session, customer: Customer, *, data: dict) -> Customer:
    for key, value in data.items():
        setattr(customer, key, value)
    db.flush()
    return customer


def delete(db: Session, customer: Customer) -> None:
    db.delete(customer)


def _filtered(stmt, *, organisation_id: int, search: Optional[str]):
    stmt = stmt.where(Customer.organisation_id == organisation_id)
    if search:
        pattern = f"%{search.strip()}%"
        stmt = stmt.where(
            or_(
                Customer.first_name.ilike(pattern),
                Customer.last_name.ilike(pattern),
                Customer.email.ilike(pattern),
                Customer.phone.ilike(pattern),
                Customer.external_id.ilike(pattern),
                (Customer.first_name + " " + Customer.last_name).ilike(pattern),
            )
        )
    return stmt


def list_customers(
    db: Session, *, organisation_id: int, search: Optional[str], limit: int, offset: int
) -> list[Customer]:
    stmt = _filtered(select(Customer), organisation_id=organisation_id, search=search)
    stmt = stmt.order_by(Customer.first_name, Customer.last_name, Customer.id).limit(limit).offset(offset)
    return list(db.execute(stmt).scalars().all())


def count_customers(db: Session, *, organisation_id: int, search: Optional[str]) -> int:
    stmt = _filtered(select(func.count()).select_from(Customer), organisation_id=organisation_id, search=search)
    return db.execute(stmt).scalar_one()


def response_stats(db: Session, customer_ids: list[int]) -> dict[int, tuple[int, Optional[object]]]:
    """Finished responses per customer: (count, last submitted at)."""
    from modules.submissions.model import Submission
    from modules.submissions.repository import sender_may_be_told

    if not customer_ids:
        return {}
    rows = db.execute(
        select(Submission.customer_id, func.count(), func.max(Submission.submitted_at))
        .where(
            Submission.customer_id.in_(customer_ids),
            Submission.status.in_(("submitted", "late")),
            sender_may_be_told(),
        )
        .group_by(Submission.customer_id)
    ).all()
    return {cid: (n, last) for cid, n, last in rows}


def search(
    db: Session, *, organisation_id: int, search: Optional[str], limit: int
) -> list[Customer]:
    stmt = select(Customer).where(Customer.organisation_id == organisation_id)
    if search:
        pattern = f"%{search}%"
        stmt = stmt.where(
            or_(Customer.first_name.ilike(pattern), Customer.last_name.ilike(pattern))
        )
    return list(db.execute(stmt.order_by(Customer.id).limit(limit)).scalars().all())
