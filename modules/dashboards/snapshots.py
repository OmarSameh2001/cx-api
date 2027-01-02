"""Snapshots of dashboards, sent on a schedule (T4.9.4).

When a schedule is due, each of its people gets a snapshot of their own: the
dashboard opened as them, and every chart worked out as them. Somebody who may
not open it gets nothing. The message holds only a link, and the snapshot opens
for the person it was made for and nobody else, admins included.

What is kept are rows with ids, as in cache.py: names are read when it is
opened. It is checked again then: whoever lost the dashboard loses the
snapshot, and a chart whose source they can't see any more, or see less or other
units of, or whose form was made anonymous since, is a locked place.

The job's system session only finds what is due; the rest runs in the organisation's
own session.
"""

import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from loguru import logger
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from common import turns
from common.errors import AppError
from common.fingerprint import fingerprint
from config import DashboardsEnv as Env
from db import organisation_session
from modules.audit import service as audit
from modules.auth import service as auth
from modules.auth.dto import EmployeePrincipal
from modules.calendars import service as calendars
from modules.notifications import service as notifications
from modules.schemas.dto import Query
from modules.submissions import service as submissions

from . import repository, schedules, service
from .dto import FilterValue, SnapshotRead
from .model import DashboardSchedule, DashboardSnapshot

TEMPLATE = "dashboard.snapshot"
MOST_ATTEMPTS = 3
# longer than one may take: a worker that was killed leaves it to another after that
HOLD = timedelta(minutes=10)
SECONDS_EACH = 120
MOST_BYTES = 3_000_000
BATCH = 50


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- the job ---------------------------------------------------------------------------


def due_schedules(db: Session) -> list[tuple[int, int]]:
    """(id, organisation), each organisation in turn. On the job's system session."""
    return _due(db, DashboardSchedule, DashboardSchedule.next_run_at, [
        DashboardSchedule.is_active.is_(True), DashboardSchedule.next_run_at <= _now(),
    ])


def due_snapshots(db: Session) -> list[tuple[int, int]]:
    return _due(db, DashboardSnapshot, DashboardSnapshot.next_attempt_at, [
        DashboardSnapshot.status == "pending", DashboardSnapshot.next_attempt_at <= _now(),
    ])


def _due(db: Session, model: Any, when: Any, due: list[Any]) -> list[tuple[int, int]]:
    return repository.organisations_of(db, model, turns.due_ids(db, model, when, due, limit=BATCH))


def start_all(due: list[tuple[int, int]]) -> int:
    return sum(_one(start, organisation_id, id_) is True for id_, organisation_id in due)


def take_all(due: list[tuple[int, int]]) -> dict[str, int]:
    counts, began = {"sent": 0, "skipped": 0, "failed": 0}, time.monotonic()
    for snapshot_id, organisation_id in due:
        if time.monotonic() - began > Env.DASHBOARD_SNAPSHOTS_MAX_SECONDS:
            break
        became = _one(take, organisation_id, snapshot_id)
        if became in counts:
            counts[became] += 1
    return counts


def _one(work: Any, organisation_id: int, id_: int) -> Any:
    """One that fails doesn't stop the others."""
    try:
        with organisation_session(organisation_id) as db:
            return work(db, organisation_id, id_)
    except Exception as exc:
        logger.error("dashboards: {} {} failed ({})", work.__name__, id_, type(exc).__name__)
        return None


def start(db: Session, organisation_id: int, schedule_id: int) -> bool:
    """Notes who is to get one, and when the schedule is next due, in one transaction."""
    # the dashboard before its schedule, as whoever changes the schedule takes them
    seen = repository.get_schedule(db, schedule_id, organisation_id)
    if seen is None or repository.get_dashboard(db, seen.dashboard_id, organisation_id, lock=True) is None:
        return False
    row = repository.get_schedule(db, schedule_id, organisation_id, lock=True, skip_locked=True)
    now = _now()
    if row is None or not row.is_active or row.next_run_at > now:
        return False
    zone = calendars.for_organisation(db, organisation_id).timezone
    # one that was missed is sent once, not once per time it was missed
    row.next_run_at = schedules.next_run(row.frequency, row.day, row.hour, zone, after=now)
    if auth.organisation_ended(db, organisation_id):
        db.commit()
        return False
    dashboard = repository.get_dashboard(db, row.dashboard_id, organisation_id)
    maker = auth.principal_of(db, row.created_by, organisation_id)
    if maker is None or not service.may_share(db, dashboard, maker):
        # nobody who may send it says so any more
        row.is_active = False
        audit.record(db, "dashboard.schedule_stopped", entity=dashboard, data={
            "title": dashboard.name, "schedule_id": row.id,
        })
        db.commit()
        return False
    row.last_run_at = now
    first, last = schedules.days_of(row.period, now.astimezone(ZoneInfo(zone)).date())
    for recipient_id in row.recipient_ids:
        if auth.principal_of(db, recipient_id, organisation_id) is not None:
            db.add(DashboardSnapshot(
                organisation_id=organisation_id, dashboard_id=row.dashboard_id, schedule_id=row.id,
                recipient_id=recipient_id, status="pending", attempts=0, next_attempt_at=now, period_from=first,
                period_to=last,
            ))
    db.commit()
    return True


def _filters(row: DashboardSnapshot) -> list[FilterValue]:
    if row.period_from is None:
        return []
    return [FilterValue.model_validate({"dimension": "submitted_at", "from": row.period_from, "to": row.period_to})]


def _rule_about_them(employee: EmployeePrincipal) -> Optional[str]:
    """Which responses about themselves are kept from them (others.py), as the
    query that finds them: it holds all that this goes by, their role and units
    too. Not what it finds: another response about them changes nothing here."""
    kept = submissions.kept_from_subject(employee)
    if kept is None:
        return None
    compiled = kept.compile(dialect=postgresql.dialect())
    return repr((str(compiled), sorted((name, repr(value)) for name, value in compiled.params.items())))


def _state(db: Session, asked: service.Prepared, employee: EmployeePrincipal) -> str:
    """What has to be as it was for its rows to be told again."""
    source, organisation_id = asked.plan.source, employee.organisation_id
    forms: set[int] = set()  # a table's or a dataset's rows are of no form
    if source.type == "form":
        forms = {source.form_id}
    elif source.type in ("workflow", "workflow_tasks"):
        forms = repository.forms_of_workflow(db, source.workflow_id, organisation_id)
    anonymous = sorted(forms.intersection(repository.anonymous_forms(db, organisation_id))) if forms else []
    return fingerprint({
        "kept_from_them": _rule_about_them(employee),
        "units": None if asked.units is None else sorted(asked.units), "scope": asked.scope, "anonymous": anonymous,
        "columns": sorted(asked.fields),
    })


def _answers(db: Session, row: DashboardSnapshot, widgets: list[dict[str, Any]], employee: EmployeePrincipal) -> dict[str, Any]:
    filters = _filters(row)
    until, size, out = time.monotonic() + SECONDS_EACH, 0, {}
    for widget in widgets:
        if widget.get("locked"):
            continue
        out[widget["id"]] = None
        if time.monotonic() > until:
            continue
        query = Query.model_validate(widget["chart"]["query"])
        try:
            asked, rows, truncated = service.work_out(db, query, filters, employee, locale="en")
            answer = {"rows": rows, "truncated": truncated, "state": _state(db, asked, employee)}
        except AppError:
            continue  # the chart says that it couldn't be worked out
        size += len(json.dumps(answer))
        if size <= MOST_BYTES:
            out[widget["id"]] = answer
    return out


def take(db: Session, organisation_id: int, snapshot_id: int) -> str:
    row = repository.get_snapshot(db, snapshot_id, organisation_id, lock=True, skip_locked=True)
    if row is None or row.status != "pending" or row.next_attempt_at > _now():
        return "nothing"
    if row.attempts >= MOST_ATTEMPTS:
        row.status = "failed"
        db.commit()
        return "failed"
    row.attempts, row.next_attempt_at = row.attempts + 1, _now() + HOLD
    db.commit()
    claimed = row.next_attempt_at

    employee = auth.principal_of(db, row.recipient_id, organisation_id)
    shown: Optional[dict[str, Any]] = None
    if employee is not None and "dashboards:read" in employee.permissions:
        try:
            dashboard = service.get_dashboard(db, row.dashboard_id, employee)
            shown, name = dashboard.definition, dashboard.name
        except AppError:
            pass
    if shown is None:
        row.status = "skipped"
        db.commit()
        return "skipped"
    answers = _answers(db, row, shown["widgets"], employee)
    db.refresh(row, with_for_update=True)
    if row.status != "pending" or row.next_attempt_at != claimed:
        # taken by another, or responses were erased meanwhile (forget): the next run takes it
        db.rollback()
        return "nothing"
    row.definition, row.answers, row.status, row.taken_at = shown, answers, "done", _now()
    notifications.notify(
        db, organisation_id=organisation_id, recipient_ids=[row.recipient_id], template=TEMPLATE,
        params={"dashboard": name}, link=f"/visualisation/snapshots/{row.id}", channels=("in_app", "email"),
    )
    db.commit()
    return "sent"


# --- opening one -----------------------------------------------------------------------


def read(db: Session, snapshot_id: int, employee: EmployeePrincipal, *, locale: str) -> SnapshotRead:
    row = repository.get_snapshot(db, snapshot_id, employee.organisation_id)
    if (
        row is None or row.recipient_id != employee.id or row.status != "done"
        or row.taken_at < _now() - timedelta(days=Env.DASHBOARD_SNAPSHOT_DAYS)
    ):
        raise AppError(404, "dashboards.snapshot_not_found")
    try:
        dashboard, _ = service.get_opened(db, row.dashboard_id, employee)
    except AppError:
        raise AppError(404, "dashboards.snapshot_not_found") from None
    filters, widgets, results = _filters(row), [], {}
    for widget in row.definition["widgets"]:
        if widget.get("locked"):
            widgets.append(widget)
            continue
        answer, told = row.answers.get(widget["id"]), None
        query = Query.model_validate(widget["chart"]["query"])
        try:
            asked = service.prepare(db, query, filters, employee, locale=locale)
            asked.statement()  # that every field is still theirs to ask for
            if answer is not None:
                if answer["state"] != _state(db, asked, employee):
                    raise AppError(404, "dashboards.snapshot_not_found")
                told = service.tell(
                    db, query, asked, answer["rows"], answer["truncated"], employee, locale=locale,
                    with_places=widget["chart"]["type"] == "map",
                )
        except AppError:
            widgets.append(service.locked_widget(widget))
            continue
        widgets.append(widget)
        results[widget["id"]] = told
    return SnapshotRead(
        id=row.id, dashboard_id=dashboard.id, name=dashboard.name, taken_at=row.taken_at, period_from=row.period_from,
        period_to=row.period_to, definition={**row.definition, "widgets": widgets, "filters": []}, results=results,
    )


# --- what is over ------------------------------------------------------------------------


def purge(db: Session) -> dict[str, int]:
    """Files, links and snapshots whose time is up. Over every organisation."""
    from .files import KEPT

    now = _now()
    counts = repository.purge(
        db, files_before=now - KEPT, links_before=now, snapshots_before=now - timedelta(days=Env.DASHBOARD_SNAPSHOT_DAYS),
    )
    db.commit()
    return counts


def forget(db: Session, organisation_id: int, *, older_than: Optional[datetime] = None) -> None:
    """Once responses are erased: no snapshot or file that may count them, or
    hold what a workflow copied from them into a table, stays. One that is being
    taken is taken again. `older_than`: only responses from before then were
    erased, so a snapshot of later days' responses alone stays.

    Call it in the erasure's transaction, and again after its commit: one that
    began in between had read what was there before. No commit."""
    repository.forget_snapshots(
        db, organisation_id, now=_now(), later_than=None if older_than is None else older_than.date() + timedelta(days=1),
    )
