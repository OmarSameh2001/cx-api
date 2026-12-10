from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .model import CustomDomain


def list_domains(db: Session, organisation_id: int) -> list[CustomDomain]:
    return list(db.scalars(
        select(CustomDomain).where(CustomDomain.organisation_id == organisation_id).order_by(CustomDomain.hostname)
    ))


def count_domains(db: Session, organisation_id: int) -> int:
    return db.scalar(select(func.count()).select_from(CustomDomain).where(
        CustomDomain.organisation_id == organisation_id)) or 0


def get_domain(db: Session, domain_id: int) -> Optional[CustomDomain]:
    return db.get(CustomDomain, domain_id)


def get_by_hostname(db: Session, hostname: str) -> Optional[CustomDomain]:
    return db.scalars(select(CustomDomain).where(CustomDomain.hostname == hostname)).first()


def first_verified(db: Session, organisation_id: int) -> Optional[str]:
    """The organisation's verified domain its links use: the first by name,
    as the app lists them."""
    return db.scalar(
        select(CustomDomain.hostname)
        .where(CustomDomain.organisation_id == organisation_id, CustomDomain.status == "verified")
        .order_by(CustomDomain.hostname)
        .limit(1)
    )


def verified_hosts(db: Session) -> dict[str, int]:
    """hostname -> organisation id, for every verified domain."""
    rows = db.execute(
        select(CustomDomain.hostname, CustomDomain.organisation_id).where(CustomDomain.status == "verified")
    ).all()
    return {r.hostname: r.organisation_id for r in rows}


def add(db: Session, row: CustomDomain) -> CustomDomain:
    db.add(row)
    db.flush()
    return row


def delete(db: Session, row: CustomDomain) -> None:
    db.delete(row)
