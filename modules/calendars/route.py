from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import CalendarRead, CalendarSet, CalendarUnit

# Every employee reads the organisation's and their own unit's, only an admin
# another unit's or changes any (checked in the service): the organisation is
# always the caller's, from the token.
router = APIRouter(prefix="/business-calendar", tags=["business-calendar"])

# a row id: past this it is no unit's
_UNIT = {"ge": 1, "le": 2_147_483_647}


@router.get("", response_model=CalendarRead)
def get_calendar(
    unit_id: Optional[int] = Query(None, **_UNIT),
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """The working days, hours and holidays of the organisation, or of a unit:
    its own, or the organisation's when it has none."""
    return controller.get_calendar(db, employee, unit_id)


@router.get("/units", response_model=list[CalendarUnit])
def list_units(db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    """The units that have their own calendar."""
    return controller.list_units(db, employee)


@router.put("", response_model=CalendarRead)
def set_calendar(
    payload: CalendarSet,
    unit_id: Optional[int] = Query(None, **_UNIT),
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """Replaces the whole calendar."""
    return controller.set_calendar(db, payload, employee, unit_id)


@router.delete("", response_model=CalendarRead)
def remove_calendar(
    unit_id: int = Query(..., **_UNIT),
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """Returns a unit to the organisation's calendar."""
    return controller.remove_calendar(db, employee, unit_id)
