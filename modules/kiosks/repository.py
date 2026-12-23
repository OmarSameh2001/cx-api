from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from modules.submissions.model import Submission

from .model import Kiosk


def list_kiosks(db: Session, organisation_id: int) -> list[Kiosk]:
    return list(db.scalars(
        select(Kiosk)
        .where(Kiosk.organisation_id == organisation_id)
        .options(selectinload(Kiosk.form), selectinload(Kiosk.unit))
        .order_by(Kiosk.name, Kiosk.id)
    ))


def get_kiosk(db: Session, kiosk_id: int) -> Optional[Kiosk]:
    return db.get(Kiosk, kiosk_id)


def organisation_of_token_hash(db: Session, token_hash: str) -> Optional[int]:
    """Whose kiosk a tablet's token belongs to, and nothing else about it."""
    return db.scalar(select(Kiosk.organisation_id).where(Kiosk.token_hash == token_hash))


def organisation_of_code_hash(db: Session, code_hash: str) -> Optional[int]:
    """Whose kiosk a pairing code is for, and nothing else about it."""
    return db.scalar(select(Kiosk.organisation_id).where(Kiosk.pairing_code_hash == code_hash))


def get_by_token_hash(db: Session, token_hash: str) -> Optional[Kiosk]:
    return db.scalars(select(Kiosk).where(Kiosk.token_hash == token_hash)).first()


def get_by_code_hash(db: Session, code_hash: str, *, lock: bool = False) -> Optional[Kiosk]:
    query = select(Kiosk).where(Kiosk.pairing_code_hash == code_hash)
    if lock:
        query = query.with_for_update()
    return db.scalars(query).first()


def add(db: Session, row: Kiosk) -> Kiosk:
    db.add(row)
    db.flush()
    return row


def delete(db: Session, row: Kiosk) -> None:
    db.delete(row)


def received(db: Session, kiosk_id: int, client_id: str) -> Optional[Submission]:
    """The response this device already sent under this id, if any."""
    return db.scalars(
        select(Submission).where(Submission.kiosk_id == kiosk_id, Submission.client_id == client_id)
    ).first()
