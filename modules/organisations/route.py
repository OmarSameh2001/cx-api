from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.orm import Session

from common.decorator.platform_admin import db_for_caller, platform_admin, platform_admin_db
from common.dto import Page
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import OrganisationCreate, OrganisationRead, OrganisationSummary, OrganisationUpdate

# Access is not a role permission:
#   platform admin      every organisation; create, edit, delete
#   organisation admin  own organisation; read and edit (not billing fields)
#   other employees     own organisation; read only
router = APIRouter(prefix="/organisations", tags=["organisations"])


@router.get("", response_model=Page[OrganisationSummary])
def list_organisations(
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(db_for_caller),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.list_organisations(db, viewer=employee, limit=limit, offset=offset)


@router.post("", response_model=OrganisationRead, status_code=status.HTTP_201_CREATED)
def create_organisation(
    payload: OrganisationCreate,
    db: Session = Depends(platform_admin_db),
    _: EmployeePrincipal = Depends(platform_admin),
):
    return controller.create_organisation(db, payload)


@router.get("/{org_id}", response_model=OrganisationRead)
def get_organisation(
    org_id: int,
    db: Session = Depends(db_for_caller),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.get_organisation(db, org_id, employee)


@router.patch("/{org_id}", response_model=OrganisationRead)
def update_organisation(
    org_id: int,
    payload: OrganisationUpdate,
    db: Session = Depends(db_for_caller),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.update_organisation(db, org_id, payload, employee)


@router.delete("/{org_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_organisation(
    org_id: int,
    db: Session = Depends(platform_admin_db),
    _: EmployeePrincipal = Depends(platform_admin),
):
    controller.delete_organisation(db, org_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
