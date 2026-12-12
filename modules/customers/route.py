from typing import Optional

from common.dto import CleanStr
from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.orm import Session

from common.decorator.permission import require_permission
from common.dto import Page
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee
from modules.submissions.dto import SubmissionRead

from . import controller
from .dto import CustomerCreate, CustomerRead, CustomerSummary, CustomerUpdate

# Every route works inside the caller's organisation only (T2.5.4).
router = APIRouter(prefix="/customers", tags=["customers"])


@router.get("", response_model=Page[CustomerSummary])
@require_permission("customers:read")
def list_customers(
    # name, email, phone or external id
    search: Optional[CleanStr] = Query(default=None, max_length=100),
    limit: int = Query(default=25, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.list_customers(db, viewer=employee, search=search, limit=limit, offset=offset)


@router.post("", response_model=CustomerRead, status_code=status.HTTP_201_CREATED)
@require_permission("customers:create")
def create_customer(
    payload: CustomerCreate,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.create_customer(db, payload, employee)


@router.get("/{customer_id}", response_model=CustomerRead)
@require_permission("customers:read")
def get_customer(
    customer_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.get_customer(db, customer_id, employee)


@router.get("/{customer_id}/responses", response_model=Page[SubmissionRead])
@require_permission("customers:read")
def list_customer_responses(
    customer_id: int,
    limit: int = Query(default=25, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """The customer's responses: all of them for reviewers, otherwise those
    to forms the caller created."""
    return controller.list_responses(db, customer_id, employee, limit=limit, offset=offset)


@router.patch("/{customer_id}", response_model=CustomerRead)
@require_permission("customers:update")
def update_customer(
    customer_id: int,
    payload: CustomerUpdate,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.update_customer(db, customer_id, payload, employee)


@router.delete("/{customer_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_permission("customers:delete")
def delete_customer(
    customer_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    controller.delete_customer(db, customer_id, employee)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
