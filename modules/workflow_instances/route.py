from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Path, Query, Request
from sqlalchemy.orm import Session

from common import i18n
from common.decorator.permission import require_permission
from common.dto import Page
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import InstancePath, InstanceRead, InstanceStatus, InstanceSummary, StuckInstance

# The organisation is always the caller's, from the token.
router = APIRouter(prefix="/workflow-instances", tags=["workflow-instances"])

InstanceId = Annotated[int, Path(ge=1, le=9_223_372_036_854_775_807)]


@router.get("", response_model=Page[InstanceSummary])
@require_permission("workflows:read")
def list_instances(
    request: Request,
    status: Optional[InstanceStatus] = None,
    workflow_id: Optional[int] = Query(default=None, ge=1, le=2_147_483_647),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The runs of the organisation's workflows, last changed first."""
    return controller.list_instances(
        db, employee, i18n.request_locale(request), status=status, workflow_id=workflow_id, limit=limit, offset=offset
    )


# before /{instance_id}, which would take "stuck" for an id
@router.get("/stuck", response_model=Page[StuckInstance])
@require_permission("workflows:read")
def list_stuck(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The runs that need somebody, each with the reason."""
    return controller.list_stuck(db, employee, i18n.request_locale(request), limit=limit, offset=offset)


@router.get("/{instance_id}", response_model=InstanceRead)
@require_permission("workflows:read")
def get_instance(
    instance_id: InstanceId, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.get_instance(db, instance_id, employee, i18n.request_locale(request))


@router.get("/{instance_id}/path", response_model=InstancePath)
@require_permission("workflows:read")
def get_path(
    instance_id: InstanceId, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The way a run has gone through its version of the workflow, to draw on the canvas."""
    return controller.get_path(db, instance_id, employee)


@router.post("/{instance_id}/cancel", response_model=InstanceRead)
@require_permission("workflows:read", "workflows:publish")
def cancel(
    instance_id: InstanceId, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Stops a run and the runs it started. Once cancelled, asking again changes nothing."""
    return controller.cancel(db, instance_id, employee, i18n.request_locale(request))


@router.post("/{instance_id}/retry", response_model=InstanceRead)
@require_permission("workflows:read", "workflows:publish")
def retry(
    instance_id: InstanceId, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Takes the step that a failed run stopped at again."""
    return controller.retry(db, instance_id, employee, i18n.request_locale(request))
