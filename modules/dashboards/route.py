from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, Header, Path, Query, Request, status
from sqlalchemy.orm import Session

from common import i18n
from common.decorator.permission import require_permission
from common.dto import CleanStr, Page
from common.rate_limit import enforce
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import (
    BrokenWidgets, OtherSourceRead,
    DashboardCreate, DashboardRead, DashboardSummary, DashboardUpdate, QueryResult, QueryRun, ReadyMade,
    SavedQueryCreate, SavedQueryList, SavedQueryRead, SourceList, SourceRead,
)

# The organisation and units are always the caller's, from the token. Whose
# responses they see is the results rule (service.py), not these permissions.
router = APIRouter(prefix="/dashboards", tags=["dashboards"])

QUERIES_PER_MINUTE = 300

OtherKind = Literal["workflow", "workflow_tasks", "table", "dataset"]
SourceId = Annotated[int, Path(ge=1, le=2_147_483_647)]


@router.get("", response_model=Page[DashboardSummary])
@require_permission("dashboards:read")
def list_dashboards(
    q: Optional[CleanStr] = Query(default=None, max_length=120),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The dashboards the caller made or has a form in, by name."""
    return controller.list_dashboards(db, employee, q=q, limit=limit, offset=offset)


@router.post("", response_model=DashboardRead, status_code=status.HTTP_201_CREATED)
@require_permission("dashboards:update")
def create_dashboard(
    payload: DashboardCreate, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.create_dashboard(db, payload, employee)


@router.get("/sources", response_model=SourceList)
@require_permission("dashboards:read")
def list_sources(db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    """The forms the caller can make charts of."""
    return controller.list_sources(db, employee)


@router.get("/sources/forms/{form_id}", response_model=SourceRead)
@require_permission("dashboards:read")
def get_source(
    form_id: int, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.get_source(db, form_id, employee, i18n.request_locale(request))


@router.get("/sources/{kind}/{source_id}", response_model=OtherSourceRead)
@require_permission("dashboards:read")
def get_other_source(
    kind: OtherKind, source_id: SourceId, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.get_other_source(db, kind, source_id, employee, i18n.request_locale(request))


@router.get("/sources/{kind}/{source_id}/broken", response_model=BrokenWidgets)
@require_permission("dashboards:read")
def broken_by_source(
    kind: OtherKind, source_id: SourceId,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The charts, on dashboards the caller can open, that ask for a column the
    source no longer has."""
    return controller.broken_by_source(db, kind, source_id, employee)


# POST, not GET: the query is a JSON document. It reads only.
@router.post("/query", response_model=QueryResult)
@require_permission("dashboards:read")
def run_query(
    payload: QueryRun, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    enforce(f"dashboard-query:{employee.id}", QUERIES_PER_MINUTE, 60)
    return controller.run_query(db, payload, employee, i18n.request_locale(request))


@router.get("/ready-made/{form_id}", response_model=ReadyMade)
@require_permission("dashboards:read")
def get_ready_made(
    form_id: int, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """A dashboard built from the form's questions; nothing is saved."""
    enforce(f"dashboard-query:{employee.id}", QUERIES_PER_MINUTE, 60)
    return controller.get_ready_made(db, form_id, employee, i18n.request_locale(request))


@router.get("/queries", response_model=SavedQueryList)
@require_permission("dashboards:read")
def list_queries(
    form_id: Optional[int] = Query(default=None, ge=1),
    # another source than a form: "table:4"
    source: Optional[str] = Query(default=None, pattern=r"^(workflow|workflow_tasks|table|dataset):[1-9][0-9]{0,9}$"),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.list_queries(db, employee, form_id=form_id, source=source)


@router.post("/queries", response_model=SavedQueryRead, status_code=status.HTTP_201_CREATED)
@require_permission("dashboards:update")
def create_query(
    payload: SavedQueryCreate, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.create_query(db, payload, employee)


# whoever made it may delete it with update; anyone else needs delete
@router.delete("/queries/{query_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_permission("dashboards:update", "dashboards:delete", mode="any")
def delete_query(
    query_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    controller.delete_query(db, query_id, employee)


@router.get("/{dashboard_id}", response_model=DashboardRead)
@require_permission("dashboards:read")
def get_dashboard(
    dashboard_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.get_dashboard(db, dashboard_id, employee)


@router.get("/{dashboard_id}/broken", response_model=BrokenWidgets)
@require_permission("dashboards:read")
def broken_widgets(
    dashboard_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The dashboard's charts that can't be drawn from their sources any more."""
    return controller.broken_widgets(db, dashboard_id, employee)


@router.patch("/{dashboard_id}", response_model=DashboardRead)
@require_permission("dashboards:update")
def update_dashboard(
    dashboard_id: int, payload: DashboardUpdate,
    # the etag last read; required, and an older one is a 409
    if_match: Optional[str] = Header(default=None),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.update_dashboard(db, dashboard_id, payload, employee, if_match=if_match)


@router.delete("/{dashboard_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_permission("dashboards:delete")
def delete_dashboard(
    dashboard_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    controller.delete_dashboard(db, dashboard_id, employee)
