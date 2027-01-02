"""When a dashboard is sent, and to whom (T4.9.4). Its maker and admins decide,
as with sharing. Being sent it gives nobody anything: each person gets what
they may open themselves, or nothing (snapshots.py)."""

from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from common.errors import AppError
from modules.audit import service as audit
from modules.auth import service as auth
from modules.auth.dto import EmployeePrincipal
from modules.calendars import service as calendars

from . import repository, service, sharing
from .dto import RecipientRead, ScheduleList, ScheduleRead, ScheduleWrite
from .model import Dashboard, DashboardSchedule

MOST = 10


def _now() -> datetime:
    return datetime.now(timezone.utc)


def next_run(frequency: str, day: Optional[int], hour: int, zone: str, *, after: datetime) -> datetime:
    """The first such moment after `after`, on the organisation's clock."""
    here = ZoneInfo(zone)
    today = after.astimezone(here).date()
    for ahead in range(63):
        on = today + timedelta(days=ahead)
        if (frequency == "weekly" and on.weekday() != day) or (frequency == "monthly" and on.day != day):
            continue
        at = datetime.combine(on, time(hour), here).astimezone(timezone.utc)
        if at > after:
            return at
    raise ValueError("no such day")


def days_of(period: str, on: date) -> tuple[Optional[date], Optional[date]]:
    """The first and last day a snapshot of this day covers."""
    yesterday = on - timedelta(days=1)
    if period == "day":
        return yesterday, yesterday
    if period == "week":
        return on - timedelta(days=7), yesterday
    if period == "month":
        last = on.replace(day=1) - timedelta(days=1)
        return last.replace(day=1), last
    return None, None


class _Openers:
    """Who can open the dashboard, as they are now. Each is asked once."""

    def __init__(self, db: Session, dashboard: Dashboard) -> None:
        self.db, self.dashboard, self.known = db, dashboard, {}

    def has(self, employee_id: int) -> bool:
        if employee_id not in self.known:
            person = auth.principal_of(self.db, employee_id, self.dashboard.organisation_id)
            self.known[employee_id] = service.may_open(self.db, self.dashboard, person)
        return self.known[employee_id]


def _read(
    db: Session, row: DashboardSchedule, zone: str, employee: EmployeePrincipal, openers: _Openers
) -> ScheduleRead:
    names = _names(db, row.recipient_ids, employee)
    return ScheduleRead(
        id=row.id, frequency=row.frequency, day=row.day, hour=row.hour, period=row.period, is_active=row.is_active,
        recipients=[RecipientRead(id=i, name=names.get(i)) for i in row.recipient_ids],
        next_run_at=row.next_run_at if row.is_active else None, last_run_at=row.last_run_at, timezone=zone,
        some_skipped=not all(openers.has(i) for i in row.recipient_ids),
    )


def _names(db: Session, ids: list[int], employee: EmployeePrincipal) -> dict[int, str]:
    """Of those the caller may read. Themselves they always may."""
    from modules.employees import repository as employees_repository

    own = [employee.id] if employee.id in ids else []
    return {
        **sharing.names(db, "employee", ids, employee),
        **employees_repository.names_in_organisation(db, own, employee.organisation_id),
    }


def _put(
    db: Session, row: DashboardSchedule, payload: ScheduleWrite, employee: EmployeePrincipal, zone: str,
    before: set[int],
) -> None:
    added = [i for i in payload.recipient_ids if i not in before]
    if set(added) - _names(db, added, employee).keys():
        # the same for one that isn't there, and one of another organisation
        raise AppError(422, "dashboards.recipient_unknown")
    for name in ("frequency", "day", "hour", "period", "recipient_ids", "is_active"):
        setattr(row, name, getattr(payload, name))
    row.next_run_at = next_run(row.frequency, row.day, row.hour, zone, after=_now())


def _log(db: Session, action: str, dashboard: Dashboard, row: DashboardSchedule) -> None:
    audit.record(db, action, entity=dashboard, data={
        "title": dashboard.name, "schedule_id": row.id, "frequency": row.frequency, "is_active": row.is_active,
        "recipients": len(row.recipient_ids), "employee_ids": sorted(row.recipient_ids)[:sharing.LOGGED],
    })


def _zone(db: Session, organisation_id: int) -> str:
    return calendars.for_organisation(db, organisation_id).timezone


def list_schedules(db: Session, dashboard_id: int, employee: EmployeePrincipal) -> ScheduleList:
    dashboard = sharing.own(db, dashboard_id, employee)
    zone = _zone(db, employee.organisation_id)
    rows = repository.list_schedules(db, dashboard.id, employee.organisation_id)
    openers = _Openers(db, dashboard)
    return ScheduleList(items=[_read(db, row, zone, employee, openers) for row in rows], timezone=zone)


def create(db: Session, dashboard_id: int, payload: ScheduleWrite, employee: EmployeePrincipal) -> ScheduleRead:
    dashboard = sharing.own(db, dashboard_id, employee, lock=True)
    if len(repository.list_schedules(db, dashboard.id, employee.organisation_id)) >= MOST:
        raise AppError(409, "dashboards.schedules_full", limit=MOST)
    zone = _zone(db, employee.organisation_id)
    row = DashboardSchedule(
        organisation_id=employee.organisation_id, dashboard_id=dashboard.id, created_by=employee.id,
    )
    _put(db, row, payload, employee, zone, set())
    repository.add(db, row)
    _log(db, "dashboard.schedule_created", dashboard, row)
    return _saved(db, dashboard, row, zone, employee)


def _saved(
    db: Session, dashboard: Dashboard, row: DashboardSchedule, zone: str, employee: EmployeePrincipal
) -> ScheduleRead:
    db.flush()
    read = _read(db, row, zone, employee, _Openers(db, dashboard))
    db.commit()
    return read


def _get(
    db: Session, dashboard_id: int, schedule_id: int, employee: EmployeePrincipal
) -> tuple[Dashboard, DashboardSchedule]:
    dashboard = sharing.own(db, dashboard_id, employee, lock=True)
    row = repository.get_schedule(db, schedule_id, employee.organisation_id, lock=True)
    if row is None or row.dashboard_id != dashboard.id:
        raise AppError(404, "dashboards.schedule_not_found")
    return dashboard, row


def update(
    db: Session, dashboard_id: int, schedule_id: int, payload: ScheduleWrite, employee: EmployeePrincipal
) -> ScheduleRead:
    dashboard, row = _get(db, dashboard_id, schedule_id, employee)
    zone = _zone(db, employee.organisation_id)
    _put(db, row, payload, employee, zone, set(row.recipient_ids))
    # it goes on in the name of who last said so (snapshots.start)
    row.created_by = employee.id
    _log(db, "dashboard.schedule_updated", dashboard, row)
    return _saved(db, dashboard, row, zone, employee)


def delete(db: Session, dashboard_id: int, schedule_id: int, employee: EmployeePrincipal) -> None:
    dashboard, row = _get(db, dashboard_id, schedule_id, employee)
    _log(db, "dashboard.schedule_deleted", dashboard, row)
    repository.delete(db, row)
    db.commit()
