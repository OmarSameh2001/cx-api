from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, Header, Path, Query, Request, status
from fastapi.responses import Response
from sqlalchemy.orm import Session

from common import at_once, i18n
from common.decorator.permission import require_permission
from common.dto import CleanStr, Page
from common.rate_limit import enforce
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import (
    FileCreate, FileRead, LinkCreate, LinkList, LinkRead, ScheduleList, ScheduleRead, ScheduleWrite, SnapshotRead,
    BrokenWidgets, OtherSourceRead,
    DashboardCreate, DashboardRead, DashboardSummary, DashboardUpdate, MeasureCreate, MeasureRead, MeasureUpdate,
    QueryResult, QueryRun, ReadyMade, ReadyMadeWorkflow, Records, RecordsRun, SharingRead, SharingUpdate,
    SavedQueryCreate, SavedQueryList, SavedQueryRead, SourceList, SourceRead,
)

# The organisation and units are always the caller's, from the token. Whose
# responses they see is the results rule (service.py), not these permissions.
router = APIRouter(prefix="/dashboards", tags=["dashboards"])

QUERIES_PER_MINUTE = 300
FILES_PER_MINUTE = 10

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
    """The dashboards the caller made, has shared with them, or that are open to
    whoever sees their data and hold something the caller sees; by name."""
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


# POST, as /query; it reads only
@router.post("/records", response_model=Records)
@require_permission("dashboards:read")
def run_records(
    payload: RecordsRun, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The responses or runs behind a chart or one mark of it, of those the
    caller may open."""
    enforce(f"dashboard-query:{employee.id}", QUERIES_PER_MINUTE, 60)
    return controller.run_records(db, payload, employee, i18n.request_locale(request))


@router.post("/measures", response_model=MeasureRead, status_code=status.HTTP_201_CREATED)
@require_permission("dashboards:update")
def create_measure(
    payload: MeasureCreate, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """A calculated measure. Those of a source are read with its fields."""
    return controller.create_measure(db, payload, employee)


@router.patch("/measures/{measure_id}", response_model=MeasureRead)
@require_permission("dashboards:update")
def update_measure(
    measure_id: SourceId, payload: MeasureUpdate, if_match: Optional[str] = Header(default=None),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.update_measure(db, measure_id, payload, employee, if_match=if_match)


@router.delete("/measures/{measure_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_permission("dashboards:update")
def delete_measure(
    measure_id: SourceId, confirm: bool = Query(default=False),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """One that charts use needs `confirm`: they stop working."""
    controller.delete_measure(db, measure_id, employee, confirm=confirm)


@router.get("/ready-made/workflows/{workflow_id}", response_model=ReadyMadeWorkflow)
@require_permission("dashboards:read")
def get_ready_made_workflow(
    workflow_id: SourceId, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """A dashboard of a workflow's tasks and deadlines; nothing is saved."""
    return controller.get_ready_made_workflow(db, workflow_id, employee, i18n.request_locale(request))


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


# --- what is opened by a link, a file's id or a snapshot's (E4.9) ----------------------


@router.get("/shared/{token}", response_model=DashboardRead)
@require_permission("dashboards:read")
def open_link(
    token: Annotated[str, Path(max_length=500)],
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The dashboard of a link, only to look at, as the caller may see it."""
    enforce(f"dashboard-link:{employee.id}", 60, 60)
    return controller.open_link(db, token, employee)


@router.get("/snapshots/{snapshot_id}", response_model=SnapshotRead)
@require_permission("dashboards:read")
def get_snapshot(
    snapshot_id: Annotated[int, Path(ge=1, le=9_000_000_000_000_000)], request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """A snapshot that was made for the caller."""
    enforce(f"dashboard-query:{employee.id}", QUERIES_PER_MINUTE, 60)
    return controller.get_snapshot(db, snapshot_id, employee, i18n.request_locale(request))


@router.get("/files/{file_id}", response_model=FileRead)
@require_permission("dashboards:read")
def get_file(
    file_id: SourceId, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Whether a file the caller asked for is there."""
    return controller.get_file(db, file_id, employee)


@router.get("/files/{file_id}/content")
@require_permission("dashboards:read")
def file_content(
    file_id: SourceId, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    content, media_type, name = controller.file_content(db, file_id, employee)
    return Response(content, media_type=media_type, headers={
        "Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store",
    })


@router.post("/{dashboard_id}/files", response_model=FileRead, status_code=status.HTTP_202_ACCEPTED)
@require_permission("dashboards:read")
def create_file(
    dashboard_id: SourceId, payload: FileCreate, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Asks for the dashboard as a PNG or PDF, as the caller sees it."""
    with at_once.turn(employee.organisation_id, "export", rate=(f"dashboard-file:{employee.id}", FILES_PER_MINUTE)):
        return controller.create_file(db, dashboard_id, payload, employee, i18n.request_locale(request))


# the service asks that it is the caller's own, or that they are an admin
@router.get("/{dashboard_id}/links", response_model=LinkList)
@require_permission("dashboards:update")
def list_links(
    dashboard_id: SourceId, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.list_links(db, dashboard_id, employee)


@router.post("/{dashboard_id}/links", response_model=LinkRead, status_code=status.HTTP_201_CREATED)
@require_permission("dashboards:update")
def create_link(
    dashboard_id: SourceId, payload: LinkCreate,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.create_link(db, dashboard_id, payload, employee)


@router.delete("/{dashboard_id}/links/{link_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_permission("dashboards:update")
def revoke_link(
    dashboard_id: SourceId, link_id: SourceId,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    controller.revoke_link(db, dashboard_id, link_id, employee)


@router.get("/{dashboard_id}/schedules", response_model=ScheduleList)
@require_permission("dashboards:update")
def list_schedules(
    dashboard_id: SourceId, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.list_schedules(db, dashboard_id, employee)


@router.post("/{dashboard_id}/schedules", response_model=ScheduleRead, status_code=status.HTTP_201_CREATED)
@require_permission("dashboards:update")
def create_schedule(
    dashboard_id: SourceId, payload: ScheduleWrite,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.create_schedule(db, dashboard_id, payload, employee)


@router.put("/{dashboard_id}/schedules/{schedule_id}", response_model=ScheduleRead)
@require_permission("dashboards:update")
def update_schedule(
    dashboard_id: SourceId, schedule_id: SourceId, payload: ScheduleWrite,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.update_schedule(db, dashboard_id, schedule_id, payload, employee)


@router.delete("/{dashboard_id}/schedules/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_permission("dashboards:update")
def delete_schedule(
    dashboard_id: SourceId, schedule_id: SourceId,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    controller.delete_schedule(db, dashboard_id, schedule_id, employee)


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


# the service asks that it is the caller's own, or that they are an admin
@router.get("/{dashboard_id}/sharing", response_model=SharingRead)
@require_permission("dashboards:update")
def get_sharing(
    dashboard_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.get_sharing(db, dashboard_id, employee)


@router.put("/{dashboard_id}/sharing", response_model=SharingRead)
@require_permission("dashboards:update")
def update_sharing(
    dashboard_id: int, payload: SharingUpdate, if_match: Optional[str] = Header(default=None),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.update_sharing(db, dashboard_id, payload, employee, if_match=if_match)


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
