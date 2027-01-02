from typing import Optional

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from common import at_once, i18n
from common.rate_limit import enforce
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import (
    ChartChoices, ChartChoicesRead,
    ExportQuery, FilterOptions, OverviewQuery, OverviewResponse, ResultsQuery, ResultsResponse, SummaryQuery,
    SummaryResponse,
)

router = APIRouter(prefix="/results", tags=["results"])

EXPORTS_PER_MINUTE = 10
# a page of results asks several of these at once
QUERIES_PER_MINUTE = 120


# POST, not GET: the query is a JSON document (filters, groups, measures).
# It reads only.
@router.post("/query", response_model=ResultsResponse)
def query_results(
    payload: ResultsQuery,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    enforce(f"results-query:{employee.id}", QUERIES_PER_MINUTE, 60)
    return controller.query_results(db, payload, employee)


# Every question of a form, summarised the way its type is read: counts per
# option, averages, NPS groups, grid counts. Reads only.
@router.post("/summary", response_model=SummaryResponse)
def summarize_form(
    payload: SummaryQuery,
    request: Request,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    enforce(f"results-query:{employee.id}", QUERIES_PER_MINUTE, 60)
    # pickers' answers are named in the reader's language (T2.10.10)
    return controller.summary(db, payload, employee, i18n.request_locale(request))


# Responses, completion rate, average score and time, and NPS, CSAT and CES
# from tagged questions (T2.7.1, T2.7.3). Reads only.
@router.post("/overview", response_model=OverviewResponse)
def form_overview(
    payload: OverviewQuery,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    enforce(f"results-query:{employee.id}", QUERIES_PER_MINUTE, 60)
    return controller.overview(db, payload, employee)


@router.get("/forms/{form_id}/filter-options", response_model=FilterOptions)
def form_filter_options(
    form_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """The units, branches and employees the form's responses are about (T2.7.4)."""
    return controller.filter_options(db, form_id, employee)


@router.get("/forms/{form_id}/charts", response_model=ChartChoicesRead)
def get_form_charts(
    form_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Which charts the form's results show for each question (T4.8.2)."""
    return controller.get_charts(db, form_id, employee)


@router.put("/forms/{form_id}/charts", response_model=ChartChoicesRead)
def update_form_charts(
    form_id: int, payload: ChartChoices, if_match: Optional[str] = Header(default=None),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """By whoever may manage the form and see its results."""
    return controller.update_charts(db, form_id, payload, employee, if_match=if_match)


# The responses as CSV or Excel (T2.7.5); logged in the audit log.
@router.post("/export")
def export_responses(
    payload: ExportQuery,
    request: Request,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    with at_once.turn(employee.organisation_id, "export", rate=(f"results-export:{employee.id}", EXPORTS_PER_MINUTE)):
        content, media_type, name = controller.export(db, payload, employee, i18n.request_locale(request))
    return Response(
        content, media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"},
    )
