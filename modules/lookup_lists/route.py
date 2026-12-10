from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.orm import Session

from common.decorator.permission import require_permission
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import LookupListCreate, LookupListRead, LookupListSummary, LookupListUpdate

router = APIRouter(prefix="/lookup-lists", tags=["lookup lists"])


@router.get("", response_model=list[LookupListSummary])
@require_permission("lookup_lists:read")
def list_lists(db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    """The organisation's answer lists for picker questions (T2.10.10)."""
    return controller.list_lists(db, employee)


@router.post("", response_model=LookupListRead, status_code=status.HTTP_201_CREATED)
@require_permission("lookup_lists:create")
def create_list(
    payload: LookupListCreate, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.create_list(db, payload, employee)


@router.get("/{list_id}", response_model=LookupListRead)
@require_permission("lookup_lists:read")
def get_list(list_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    return controller.get_list(db, list_id, employee)


@router.patch("/{list_id}", response_model=LookupListRead)
@require_permission("lookup_lists:update")
def update_list(
    list_id: int, payload: LookupListUpdate,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.update_list(db, list_id, payload, employee)


@router.delete("/{list_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_permission("lookup_lists:delete")
def delete_list(list_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    controller.delete_list(db, list_id, employee)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
