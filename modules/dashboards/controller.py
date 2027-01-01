from typing import Optional

from sqlalchemy.orm import Session

from common.dto import Page
from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import (
    BrokenWidgets, OtherSourceRead,
    DashboardCreate, DashboardRead, DashboardSummary, DashboardUpdate, QueryResult, QueryRun, ReadyMade,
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
