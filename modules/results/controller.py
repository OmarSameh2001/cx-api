from typing import Optional

from sqlalchemy.orm import Session

from modules.auth.dto import EmployeePrincipal

from . import charts, service
from .dto import (
    ChartChoices, ChartChoicesRead,
    ExportQuery, FilterOptions, OverviewQuery, OverviewResponse, ResultsQuery, ResultsResponse, SummaryQuery,
    SummaryResponse,
)


def query_results(db: Session, payload: ResultsQuery, employee: EmployeePrincipal) -> ResultsResponse:
    return service.query(db, employee=employee, payload=payload)


def summary(db: Session, payload: SummaryQuery, employee: EmployeePrincipal, locale: str = "en") -> SummaryResponse:
    return service.summary(db, employee=employee, payload=payload, locale=locale)


def overview(db: Session, payload: OverviewQuery, employee: EmployeePrincipal) -> OverviewResponse:
    return service.overview(db, employee=employee, payload=payload)


def filter_options(db: Session, form_id: int, employee: EmployeePrincipal) -> FilterOptions:
    return service.filter_options(db, employee=employee, form_id=form_id)


def export(db: Session, payload: ExportQuery, employee: EmployeePrincipal, locale: str) -> tuple[bytes, str, str]:
    return service.export(db, employee=employee, payload=payload, locale=locale)


def get_charts(db: Session, form_id: int, employee: EmployeePrincipal) -> ChartChoicesRead:
    return charts.read(db, form_id, employee)


def update_charts(
    db: Session, form_id: int, payload: ChartChoices, employee: EmployeePrincipal, *, if_match: Optional[str]
) -> ChartChoicesRead:
    return charts.update(db, form_id, payload, employee, if_match=if_match)
