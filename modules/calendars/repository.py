from typing import Any, Optional

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from modules.organisations.model import Organisation
from modules.units.model import Unit

from .model import BusinessCalendar


def get_organisation(db: Session, organisation_id: int) -> Optional[Organisation]:
    return db.get(Organisation, organisation_id)


def get(db: Session, organisation_id: int) -> Optional[BusinessCalendar]:
    """The organisation's own row, never a unit's."""
    return db.scalar(select(BusinessCalendar).where(
        BusinessCalendar.organisation_id == organisation_id, BusinessCalendar.unit_id.is_(None),
    ))


def get_for_unit(db: Session, organisation_id: int, unit_id: int) -> Optional[BusinessCalendar]:
    return db.scalar(select(BusinessCalendar).where(
        BusinessCalendar.organisation_id == organisation_id, BusinessCalendar.unit_id == unit_id,
    ))


def units_with_their_own(db: Session, organisation_id: int) -> list[tuple[int, str]]:
    return [tuple(row) for row in db.execute(
        select(Unit.id, Unit.name)
        .join(BusinessCalendar, BusinessCalendar.unit_id == Unit.id)
        .where(BusinessCalendar.organisation_id == organisation_id, Unit.organisation_id == organisation_id)
        .order_by(Unit.name, Unit.id)
    )]


def add(db: Session, *, organisation_id: int, values: dict[str, Any]) -> BusinessCalendar:
    """For an organisation that has none yet, such as a new one."""
    row = BusinessCalendar(organisation_id=organisation_id, **values)
    db.add(row)
    db.flush()
    return row


def save(db: Session, *, organisation_id: int, values: dict[str, Any], unit_id: Optional[int] = None) -> None:
    """Writes the organisation's row, or a unit's, new or not. One statement,
    so two first saves at once don't collide. Each has a partial unique index,
    which ON CONFLICT names by its column and condition."""
    statement = insert(BusinessCalendar).values(organisation_id=organisation_id, unit_id=unit_id, **values)
    column, condition = (
        (BusinessCalendar.organisation_id, BusinessCalendar.unit_id.is_(None)) if unit_id is None
        else (BusinessCalendar.unit_id, BusinessCalendar.unit_id.is_not(None))
    )
    db.execute(statement.on_conflict_do_update(
        index_elements=[column], index_where=condition, set_={**values, "updated_at": func.now()},
    ))


def remove(db: Session, organisation_id: int, unit_id: int) -> bool:
    """A unit's own row; whether there was one."""
    return db.execute(delete(BusinessCalendar).where(
        BusinessCalendar.organisation_id == organisation_id, BusinessCalendar.unit_id == unit_id,
    )).rowcount > 0
