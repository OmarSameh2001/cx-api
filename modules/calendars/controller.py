from sqlalchemy.orm import Session

from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import CalendarRead, CalendarSet


def get_calendar(db: Session, viewer: EmployeePrincipal) -> CalendarRead:
    return service.get_calendar(db, viewer=viewer)


def set_calendar(db: Session, payload: CalendarSet, viewer: EmployeePrincipal) -> CalendarRead:
    return service.set_calendar(db, viewer=viewer, payload=payload)
