"""PNG and PDF files of a dashboard (T4.9.2): asked for here, drawn by a job
(render.py) as the person who asked, and theirs alone for an hour."""

from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode

from loguru import logger
from sqlalchemy.orm import Session

from common.errors import AppError
from common.fingerprint import fingerprint
from config import DashboardsEnv
from db import organisation_session
from modules.audit import service as audit
from modules.auth import service as auth
from modules.auth.dto import EmployeePrincipal

from . import repository, service
from .dto import FileCreate, FileRead
from .model import DashboardFile

JOB = "dashboards.render"
KEPT = timedelta(hours=1)
# one still not there then was lost with its worker
LOST = timedelta(minutes=5)
MOST_WAITING = 3
TYPES = {"png": "image/png", "pdf": "application/pdf"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _access(employee: EmployeePrincipal) -> str:
    return fingerprint({
        "role": employee.role_id, "admin": employee.is_admin, "permissions": sorted(employee.permissions),
        "unit": employee.unit_id, "units": sorted(employee.assigned_unit_ids),
    })


def _read(row: DashboardFile) -> FileRead:
    lost = row.status in ("pending", "running") and row.created_at < _now() - LOST
    return FileRead(id=row.id, format=row.format, status="failed" if lost else row.status)


def create(
    db: Session, dashboard_id: int, payload: FileCreate, employee: EmployeePrincipal, *, locale: str
) -> FileRead:
    if not DashboardsEnv.DASHBOARD_FILES:
        raise AppError(503, "dashboards.files_off")
    row, _ = service.get_opened(db, dashboard_id, employee)
    if repository.count_waiting_files(db, employee.organisation_id, employee.id, since=_now() - LOST) >= MOST_WAITING:
        raise AppError(429, "dashboards.files_waiting", limit=MOST_WAITING)
    file = repository.add(db, DashboardFile(
        organisation_id=employee.organisation_id, dashboard_id=row.id, employee_id=employee.id, format=payload.format,
        # taken apart and written again, so it can only be the query of an address
        query=urlencode(parse_qsl(payload.query.lstrip("?"), max_num_fields=50))[:4000], locale=locale,
        status="pending",
    ))
    audit.record(db, "dashboard.exported", entity=row, data={"title": row.name, "format": file.format})
    file_id, organisation_id = file.id, employee.organisation_id
    db.commit()
    from common.worker.dispatch import dispatch  # its registry imports this module

    try:
        dispatch(JOB, organisation_id=organisation_id, file_id=file_id)
    except Exception as exc:
        logger.error("dashboard file {} couldn't be queued ({})", file_id, type(exc).__name__)
        _finish(organisation_id, file_id, None)
    return get(db, file_id, employee)


def _own(db: Session, file_id: int, employee: EmployeePrincipal) -> DashboardFile:
    row = repository.get_file(db, file_id, employee.organisation_id)
    if row is None or row.employee_id != employee.id or row.created_at < _now() - KEPT:
        raise AppError(404, "dashboards.file_not_found")
    # they may have lost the dashboard since
    service.get_opened(db, row.dashboard_id, employee)
    return row


def get(db: Session, file_id: int, employee: EmployeePrincipal) -> FileRead:
    return _read(_own(db, file_id, employee))


def content(db: Session, file_id: int, employee: EmployeePrincipal) -> tuple[bytes, str, str]:
    row = _own(db, file_id, employee)
    # Their role or units changed since: it may show more than they may see now.
    # Read anew, as the job did: a token's list of units may be older
    now = auth.principal_of(db, employee.id, employee.organisation_id)
    if row.status != "done" or row.content is None or now is None or row.access != _access(now):
        raise AppError(404, "dashboards.file_not_found")
    return row.content, TYPES[row.format], f"dashboard-{row.dashboard_id}.{row.format}"


# --- the job -------------------------------------------------------------------------


def _finish(organisation_id: int, file_id: int, made: bytes | None) -> None:
    with organisation_session(organisation_id) as db:
        row = repository.get_file(db, file_id, organisation_id, lock=True)
        if row is not None:
            row.content, row.status = made, "failed" if made is None else "done"
            db.commit()


def render(organisation_id: int, file_id: int) -> str:
    """Draws one file. A second run of the same job finds nothing to do."""
    with organisation_session(organisation_id) as db:
        row = repository.get_file(db, file_id, organisation_id, lock=True)
        if row is None or row.status != "pending":
            return "nothing"
        row.status = "running"
        # as they are now, not as they were when they asked
        employee = auth.principal_of(db, row.employee_id, organisation_id)
        row.access = None if employee is None else _access(employee)
        wanted = (row.dashboard_id, row.query, row.locale, row.format)
        db.commit()
    made = None
    if employee is not None:
        from . import render as renderer  # Playwright is only where files are drawn

        try:
            made = renderer.draw(employee, *wanted)
        except Exception as exc:
            # its text may hold what is on the page
            logger.error("dashboard file {} failed ({})", file_id, type(exc).__name__)
    _finish(organisation_id, file_id, made)
    return "failed" if made is None else "done"
