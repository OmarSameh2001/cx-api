from typing import Optional

from sqlalchemy.orm import Session

from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import CalendarRead, CalendarSet, CalendarUnit


def get_calendar(db: Session, viewer: EmployeePrincipal, unit_id: Optional[int]) -> CalendarRead:
    return service.get_calendar(db, viewer=viewer, unit_id=unit_id)


def list_units(db: Session, viewer: EmployeePrincipal) -> list[CalendarUnit]:
    return service.list_units(db, viewer=viewer)


def set_calendar(
    db: Session, payload: CalendarSet, viewer: EmployeePrincipal, unit_id: Optional[int],
) -> CalendarRead:
    return service.set_calendar(db, viewer=viewer, payload=payload, unit_id=unit_id)


def remove_calendar(db: Session, viewer: EmployeePrincipal, unit_id: int) -> CalendarRead:
    return service.remove_calendar(db, viewer=viewer, unit_id=unit_id)
