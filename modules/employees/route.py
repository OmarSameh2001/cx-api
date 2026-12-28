from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.orm import Session

from common.decorator.permission import require_permission
from common.dto import Page
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import EmployeeBrief, EmployeeCreate, EmployeeRead, EmployeeSummary, EmployeeUpdate, OpenTasks

router = APIRouter(prefix="/employees", tags=["employees"])


@router.get("", response_model=Page[EmployeeSummary])
@require_permission("employees:read")
def list_employees(
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.list_employees(
        db,
        organisation_id=employee.organisation_id,
        assigned_unit_ids=employee.assigned_unit_ids,
        limit=limit,
        offset=offset,
        whole_organisation=employee.is_admin or employee.is_platform_admin,
    )


@router.post("", response_model=EmployeeRead, status_code=status.HTTP_201_CREATED)
@require_permission("employees:create")
def create_employee(
    payload: EmployeeCreate,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.create_employee(db, payload, employee)


@router.get("/{employee_id}", response_model=EmployeeRead)
@require_permission("employees:read")
def get_employee(
    employee_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.get_employee(
        db, employee_id, employee.organisation_id, employee.assigned_unit_ids
    )


@router.get("/{employee_id}/reports", response_model=list[EmployeeBrief])
@require_permission("employees:read")
def direct_reports(
    employee_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """Who reports to this employee directly (T2.5.3)."""
    return controller.direct_reports(db, employee_id, employee)


@router.get("/{employee_id}/chain", response_model=list[EmployeeBrief])
@require_permission("employees:read")
def management_chain(
    employee_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """The employee's manager, theirs and so on up, nearest first (T2.5.3)."""
    return controller.management_chain(db, employee_id, employee)


@router.get("/{employee_id}/open-tasks", response_model=OpenTasks)
@require_permission("employees:update")
def open_tasks(
    employee_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """How many unfinished workflow tasks only this employee can do: asked
    before deactivating them or changing their role or unit. A number only."""
    return controller.open_tasks(db, employee_id, employee)


@router.patch("/{employee_id}", response_model=EmployeeRead)
@require_permission("employees:update")
def update_employee(
    employee_id: int,
    payload: EmployeeUpdate,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.update_employee(db, employee_id, payload, employee)


@router.delete("/{employee_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_permission("employees:delete")
def delete_employee(
    employee_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    controller.delete_employee(db, employee_id, employee)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
