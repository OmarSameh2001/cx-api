from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from modules.organisations.model import Organisation

from .model import BusinessCalendar


def get_organisation(db: Session, organisation_id: int) -> Optional[Organisation]:
    return db.get(Organisation, organisation_id)


def get(db: Session, organisation_id: int) -> Optional[BusinessCalendar]:
    return db.scalar(select(BusinessCalendar).where(BusinessCalendar.organisation_id == organisation_id))


def add(db: Session, *, organisation_id: int, values: dict[str, Any]) -> BusinessCalendar:
    """For an organisation that has none yet, such as a new one."""
    row = BusinessCalendar(organisation_id=organisation_id, **values)
    db.add(row)
    db.flush()
    return row


def save(db: Session, *, organisation_id: int, values: dict[str, Any]) -> None:
    """Writes the organisation's one row, new or not. One statement, so two
    first saves at once don't collide."""
    statement = insert(BusinessCalendar).values(organisation_id=organisation_id, **values)
    db.execute(statement.on_conflict_do_update(
        index_elements=[BusinessCalendar.organisation_id],
        set_={**values, "updated_at": func.now()},
    ))
