"""An organisation's business calendar (E3.6): its timezone, weekend, working
hours and holidays. Deadlines count its working hours and leave rules its
working days (common/services/business_time.py).

One per organisation, and until one is saved the defaults below hold. A unit
may have its own (E4.2a); one without goes by the organisation's, not by its
parent unit's. Every employee may read the organisation's and their own
unit's; only an admin (organisation admin or platform admin) reads another
unit's or changes any, always in the caller's organisation, and each change is
audited.
"""

from datetime import date, time
from functools import lru_cache
from typing import Any, Optional
from zoneinfo import available_timezones

from sqlalchemy.orm import Session

from common.errors import AppError
from common.services import business_time
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.units import repository as units_repository
from modules.units.model import Unit

from . import repository
from .dto import CalendarRead, CalendarSet, CalendarUnit

DEFAULTS = {
    "timezone": "Africa/Cairo",
    "weekend_days": [5, 6],
    "work_start": time(9, 0),
    "work_end": time(17, 0),
    "holidays": [],
}


@lru_cache(maxsize=1)
def _timezones() -> frozenset[str]:
    return frozenset(available_timezones())


def _is_admin(viewer: EmployeePrincipal) -> bool:
    return viewer.is_admin or viewer.is_platform_admin


def _ensure_admin(viewer: EmployeePrincipal) -> None:
    if not _is_admin(viewer):
        raise AppError(403, "calendars.admin_only")


def _unit(db: Session, unit_id: int, organisation_id: int) -> Unit:
    unit = units_repository.get_unit(db, unit_id)
    if unit is None or unit.organisation_id != organisation_id:
        raise AppError(404, "units.not_found")
    return unit


def _values(db: Session, organisation_id: int, unit_id: Optional[int] = None) -> tuple[dict[str, Any], bool, bool]:
    """The columns that hold for the unit (None: for the organisation), whether
    they are the defaults, and whether a unit takes them from the
    organisation."""
    row = None if unit_id is None else repository.get_for_unit(db, organisation_id, unit_id)
    inherited = unit_id is not None and row is None
    if row is None:
        row = repository.get(db, organisation_id)
    if row is None:
        return DEFAULTS, True, inherited
    return {name: getattr(row, name) for name in DEFAULTS}, False, inherited


def _read(
    values: dict[str, Any], is_default: bool = False, inherited: bool = False, unit_id: Optional[int] = None,
) -> CalendarRead:
    return CalendarRead(
        timezone=values["timezone"],
        weekend_days=values["weekend_days"],
        work_start=values["work_start"].strftime("%H:%M"),
        work_end=values["work_end"].strftime("%H:%M"),
        holidays=values["holidays"],
        is_default=is_default,
        inherited=inherited,
        unit_id=unit_id,
    )


def get_calendar(db: Session, *, viewer: EmployeePrincipal, unit_id: Optional[int] = None) -> CalendarRead:
    if unit_id is not None:
        # somebody else's unit reads like one there isn't
        if not _is_admin(viewer) and unit_id != viewer.unit_id:
            raise AppError(404, "units.not_found")
        _unit(db, unit_id, viewer.organisation_id)
    return _read(*_values(db, viewer.organisation_id, unit_id), unit_id=unit_id)


def list_units(db: Session, *, viewer: EmployeePrincipal) -> list[CalendarUnit]:
    _ensure_admin(viewer)
    return [CalendarUnit(id=id, name=name) for id, name in repository.units_with_their_own(db, viewer.organisation_id)]


def set_calendar(
    db: Session, *, viewer: EmployeePrincipal, payload: CalendarSet, unit_id: Optional[int] = None,
) -> CalendarRead:
    _ensure_admin(viewer)
    if payload.timezone not in _timezones():
        raise AppError(422, "calendars.unknown_timezone")
    if len(set(payload.weekend_days)) != len(payload.weekend_days):
        raise AppError(422, "calendars.weekend_repeated")
    start, end = time.fromisoformat(payload.work_start), time.fromisoformat(payload.work_end)
    if start >= end:
        raise AppError(422, "calendars.hours_order")
    if len({h.date for h in payload.holidays}) != len(payload.holidays):
        raise AppError(422, "calendars.holiday_repeated")
    org = repository.get_organisation(db, viewer.organisation_id)
    if org is None:
        raise AppError(404, "organisations.not_found")
    unit = None if unit_id is None else _unit(db, unit_id, org.id)
    values = {
        "timezone": payload.timezone,
        "weekend_days": sorted(payload.weekend_days),
        "work_start": start,
        "work_end": end,
        "holidays": [
            {"date": h.date.isoformat(), "name": h.name} for h in sorted(payload.holidays, key=lambda h: h.date)
        ],
    }
    if unit is None:
        repository.save(db, organisation_id=org.id, values=values)
        action, entity = "organisation.calendar_changed", org
    else:
        repository.save(db, organisation_id=org.id, unit_id=unit.id, values=values)
        action, entity = "unit.calendar_changed", unit
    # the holidays' names are left out: only how many there are
    audit.record(db, action, entity=entity, data={
        "title": entity.name,
        "timezone": values["timezone"],
        "weekend_days": values["weekend_days"],
        "work_start": payload.work_start,
        "work_end": payload.work_end,
        "holidays": len(values["holidays"]),
    })
    db.commit()
    return _read(values, unit_id=unit_id)


def remove_calendar(db: Session, *, viewer: EmployeePrincipal, unit_id: int) -> CalendarRead:
    """Returns a unit to the organisation's calendar. One that has none of its
    own is there already: nothing is written."""
    _ensure_admin(viewer)
    unit = _unit(db, unit_id, viewer.organisation_id)
    if repository.remove(db, viewer.organisation_id, unit.id):
        audit.record(db, "unit.calendar_removed", entity=unit, data={"title": unit.name})
        db.commit()
    return _read(*_values(db, viewer.organisation_id, unit.id), unit_id=unit.id)


def for_organisation(db: Session, organisation_id: int) -> business_time.Calendar:
    """The organisation's calendar, to count with."""
    return for_unit(db, organisation_id, None)


def for_unit(db: Session, organisation_id: int, unit_id: Optional[int]) -> business_time.Calendar:
    """The calendar to count with; the caller has settled whose. A unit without
    its own, and no unit, go by the organisation's."""
    values, _, _ = _values(db, organisation_id, unit_id)
    return business_time.Calendar(
        timezone=values["timezone"],
        weekend_days=frozenset(values["weekend_days"]),
        work_start=values["work_start"],
        work_end=values["work_end"],
        holidays=frozenset(date.fromisoformat(h["date"]) for h in values["holidays"]),
    )


def rule_data(calendar: business_time.Calendar) -> dict[str, list]:
    """What rules read as data["calendar"] (working_days_between)."""
    return {
        "weekend": sorted(calendar.weekend_days),
        "holidays": sorted(day.isoformat() for day in calendar.holidays),
    }
