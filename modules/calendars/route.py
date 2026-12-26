from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import CalendarRead, CalendarSet

# Every employee reads it, only an admin changes it (checked in the service):
# the organisation is always the caller's, from the token.
router = APIRouter(prefix="/business-calendar", tags=["business-calendar"])


@router.get("", response_model=CalendarRead)
def get_calendar(db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    """The organisation's working days, hours and holidays."""
    return controller.get_calendar(db, employee)


@router.put("", response_model=CalendarRead)
def set_calendar(
    payload: CalendarSet,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """Replaces the whole calendar."""
    return controller.set_calendar(db, payload, employee)
