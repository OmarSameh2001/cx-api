from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.orm import Session

from common.decorator.permission import require_permission
from common.dto import Page
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import CustomerAssignmentCreate, CustomerAssignmentRead, CustomerAssignmentResult

# Forms assigned to customers (T2.5.7), inside the caller's organisation only.
# Changing a form's assignments also needs the right to manage the form.
router = APIRouter(tags=["customer assignments"])


@router.get("/forms/{form_id}/customer-assignments", response_model=Page[CustomerAssignmentRead])
@require_permission("customers:read")
def list_form_assignments(
    form_id: int,
    status: Optional[Literal["pending", "answered", "overdue"]] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.list_for_form(db, form_id, employee, status=status, limit=limit, offset=offset)


@router.post(
    "/forms/{form_id}/customer-assignments", response_model=CustomerAssignmentResult,
    status_code=status.HTTP_201_CREATED,
)
@require_permission("customers:read")
def assign_customers(
    form_id: int,
    payload: CustomerAssignmentCreate,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """Each customer gets a personal link: ?invite=<invite_token> on the
    form's public link."""
    return controller.assign(db, form_id, payload, employee)


@router.delete("/forms/{form_id}/customer-assignments/{assignment_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_permission("customers:read")
def remove_assignment(
    form_id: int,
    assignment_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    controller.remove(db, form_id, assignment_id, employee)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/customers/{customer_id}/form-assignments", response_model=Page[CustomerAssignmentRead])
@require_permission("customers:read")
def list_customer_assignments(
    customer_id: int,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.list_for_customer(db, customer_id, employee, limit=limit, offset=offset)
