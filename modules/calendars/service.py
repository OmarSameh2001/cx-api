"""An organisation's business calendar (E3.6): its timezone, weekend, working
hours and holidays. Deadlines count its working hours and leave rules its
working days (common/services/business_time.py).

One per organisation, and until one is saved the defaults below hold. Every
employee may read it; only an admin (organisation admin or platform admin)
changes it, always the caller's own, and the change is audited.
"""

from datetime import date, time
from functools import lru_cache
from typing import Any
from zoneinfo import available_timezones

from sqlalchemy.orm import Session

from common.errors import AppError
from common.services import business_time
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal

from . import repository
from .dto import CalendarRead, CalendarSet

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


def _ensure_admin(viewer: EmployeePrincipal) -> None:
    if not (viewer.is_admin or viewer.is_platform_admin):
        raise AppError(403, "calendars.admin_only")


def _values(db: Session, organisation_id: int) -> tuple[dict[str, Any], bool]:
    """The organisation's columns, and whether they are the defaults."""
    row = repository.get(db, organisation_id)
    if row is None:
        return DEFAULTS, True
    return {name: getattr(row, name) for name in DEFAULTS}, False


def _read(values: dict[str, Any], is_default: bool = False) -> CalendarRead:
    return CalendarRead(
        timezone=values["timezone"],
        weekend_days=values["weekend_days"],
        work_start=values["work_start"].strftime("%H:%M"),
        work_end=values["work_end"].strftime("%H:%M"),
        holidays=values["holidays"],
        is_default=is_default,
    )


def get_calendar(db: Session, *, viewer: EmployeePrincipal) -> CalendarRead:
    return _read(*_values(db, viewer.organisation_id))


def set_calendar(db: Session, *, viewer: EmployeePrincipal, payload: CalendarSet) -> CalendarRead:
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
    values = {
        "timezone": payload.timezone,
        "weekend_days": sorted(payload.weekend_days),
        "work_start": start,
        "work_end": end,
        "holidays": [
            {"date": h.date.isoformat(), "name": h.name} for h in sorted(payload.holidays, key=lambda h: h.date)
        ],
    }
    repository.save(db, organisation_id=org.id, values=values)
    # the holidays' names are left out: only how many there are
    audit.record(db, "organisation.calendar_changed", entity=org, data={
        "title": org.name,
        "timezone": values["timezone"],
        "weekend_days": values["weekend_days"],
        "work_start": payload.work_start,
        "work_end": payload.work_end,
        "holidays": len(values["holidays"]),
    })
    db.commit()
    return _read(values)


def for_organisation(db: Session, organisation_id: int) -> business_time.Calendar:
    """The calendar to count with; the caller has settled whose."""
    values, _ = _values(db, organisation_id)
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
