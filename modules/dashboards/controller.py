from typing import Optional

from sqlalchemy.orm import Session

from common.dto import Page
from modules.auth.dto import EmployeePrincipal

from . import files, links, measures, records, schedules, service, sharing, snapshots
from .dto import (
    FileCreate, FileRead, LinkCreate, LinkList, LinkRead, ScheduleList, ScheduleRead, ScheduleWrite, SnapshotRead,
    BrokenWidgets, OtherSourceRead,
    DashboardCreate, DashboardRead, DashboardSummary, DashboardUpdate, MeasureCreate, MeasureRead, MeasureUpdate,
    QueryResult, QueryRun, ReadyMade, ReadyMadeWorkflow, Records, RecordsRun, SharingRead, SharingUpdate,
    SavedQueryCreate, SavedQueryList, SavedQueryRead, SourceList, SourceRead,
)


def list_sources(db: Session, employee: EmployeePrincipal) -> SourceList:
    return service.list_sources(db, employee)


def get_source(db: Session, form_id: int, employee: EmployeePrincipal, locale: str) -> SourceRead:
    return service.get_source(db, form_id, employee, locale=locale)


def get_other_source(db: Session, kind: str, source_id: int, employee: EmployeePrincipal, locale: str) -> OtherSourceRead:
    return service.get_other_source(db, kind, source_id, employee, locale=locale)


def broken_by_source(db: Session, kind: str, source_id: int, employee: EmployeePrincipal) -> BrokenWidgets:
    return service.broken_by_source(db, kind, source_id, employee)


def broken_widgets(db: Session, dashboard_id: int, employee: EmployeePrincipal) -> BrokenWidgets:
    return service.broken_widgets(db, dashboard_id, employee)


def run_query(db: Session, payload: QueryRun, employee: EmployeePrincipal, locale: str) -> QueryResult:
    return service.run_query(db, payload, employee, locale=locale)


def run_records(db: Session, payload: RecordsRun, employee: EmployeePrincipal, locale: str) -> Records:
    return records.run(db, payload, employee, locale=locale)


def get_sharing(db: Session, dashboard_id: int, employee: EmployeePrincipal) -> SharingRead:
    return sharing.get(db, dashboard_id, employee)


def update_sharing(
    db: Session, dashboard_id: int, payload: SharingUpdate, employee: EmployeePrincipal, *, if_match: Optional[str]
) -> SharingRead:
    return sharing.update(db, dashboard_id, payload, employee, if_match=if_match)


def create_measure(db: Session, payload: MeasureCreate, employee: EmployeePrincipal) -> MeasureRead:
    return measures.create(db, payload, employee)


def update_measure(
    db: Session, measure_id: int, payload: MeasureUpdate, employee: EmployeePrincipal, *, if_match: Optional[str]
) -> MeasureRead:
    return measures.update(db, measure_id, payload, employee, if_match=if_match)


def delete_measure(db: Session, measure_id: int, employee: EmployeePrincipal, *, confirm: bool) -> None:
    measures.delete(db, measure_id, employee, confirm=confirm)


def get_ready_made_workflow(
    db: Session, workflow_id: int, employee: EmployeePrincipal, locale: str
) -> ReadyMadeWorkflow:
    return service.get_ready_made_workflow(db, workflow_id, employee, locale=locale)


def get_ready_made(db: Session, form_id: int, employee: EmployeePrincipal, locale: str) -> ReadyMade:
    return service.get_ready_made(db, form_id, employee, locale=locale)


def list_queries(db: Session, employee: EmployeePrincipal, *, form_id: Optional[int], source: Optional[str]) -> SavedQueryList:
    return service.list_queries(db, employee, form_id=form_id, source_key=source)


def create_query(db: Session, payload: SavedQueryCreate, employee: EmployeePrincipal) -> SavedQueryRead:
    return service.create_query(db, payload, employee)


def delete_query(db: Session, query_id: int, employee: EmployeePrincipal) -> None:
    service.delete_query(db, query_id, employee)


def list_dashboards(
    db: Session, employee: EmployeePrincipal, *, q: Optional[str], limit: int, offset: int
) -> Page[DashboardSummary]:
    return service.list_dashboards(db, employee, q=q, limit=limit, offset=offset)


def create_dashboard(db: Session, payload: DashboardCreate, employee: EmployeePrincipal) -> DashboardRead:
    return service.create_dashboard(db, payload, employee)


def get_dashboard(db: Session, dashboard_id: int, employee: EmployeePrincipal) -> DashboardRead:
    return service.get_dashboard(db, dashboard_id, employee)


def update_dashboard(
    db: Session, dashboard_id: int, payload: DashboardUpdate, employee: EmployeePrincipal, *, if_match: Optional[str]
) -> DashboardRead:
    return service.update_dashboard(db, dashboard_id, payload, employee, if_match=if_match)


def delete_dashboard(db: Session, dashboard_id: int, employee: EmployeePrincipal) -> None:
    service.delete_dashboard(db, dashboard_id, employee)


def list_links(db: Session, dashboard_id: int, employee: EmployeePrincipal) -> LinkList:
    return links.list_links(db, dashboard_id, employee)


def create_link(db: Session, dashboard_id: int, payload: LinkCreate, employee: EmployeePrincipal) -> LinkRead:
    return links.create(db, dashboard_id, payload, employee)


def revoke_link(db: Session, dashboard_id: int, link_id: int, employee: EmployeePrincipal) -> None:
    links.revoke(db, dashboard_id, link_id, employee)


def open_link(db: Session, token: str, employee: EmployeePrincipal) -> DashboardRead:
    return links.open_link(db, token, employee)


def create_file(
    db: Session, dashboard_id: int, payload: FileCreate, employee: EmployeePrincipal, locale: str
) -> FileRead:
    return files.create(db, dashboard_id, payload, employee, locale=locale)


def get_file(db: Session, file_id: int, employee: EmployeePrincipal) -> FileRead:
    return files.get(db, file_id, employee)


def file_content(db: Session, file_id: int, employee: EmployeePrincipal) -> tuple[bytes, str, str]:
    return files.content(db, file_id, employee)


def list_schedules(db: Session, dashboard_id: int, employee: EmployeePrincipal) -> ScheduleList:
    return schedules.list_schedules(db, dashboard_id, employee)


def create_schedule(
    db: Session, dashboard_id: int, payload: ScheduleWrite, employee: EmployeePrincipal
) -> ScheduleRead:
    return schedules.create(db, dashboard_id, payload, employee)


def update_schedule(
    db: Session, dashboard_id: int, schedule_id: int, payload: ScheduleWrite, employee: EmployeePrincipal
) -> ScheduleRead:
    return schedules.update(db, dashboard_id, schedule_id, payload, employee)


def delete_schedule(db: Session, dashboard_id: int, schedule_id: int, employee: EmployeePrincipal) -> None:
    schedules.delete(db, dashboard_id, schedule_id, employee)


def get_snapshot(db: Session, snapshot_id: int, employee: EmployeePrincipal, locale: str) -> SnapshotRead:
    return snapshots.read(db, snapshot_id, employee, locale=locale)
