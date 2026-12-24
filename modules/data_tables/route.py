from typing import Literal, Optional

from fastapi import APIRouter, Depends, Header, Query, status
from sqlalchemy.orm import Session

from common.decorator.permission import require_permission
from common.dto import CleanStr, Page
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import RowRead, RowWrite, TableCreate, TableRead, TableSummary, TableUpdate

# The organisation is always the caller's, from the token.
router = APIRouter(prefix="/data-tables", tags=["data tables"])

# either lets a caller in; which tables and rows, the service decides
REACH = ("data_tables:read", "data_tables:update")


@router.get("", response_model=Page[TableSummary])
@require_permission(*REACH, mode="any")
def list_tables(
    q: Optional[CleanStr] = Query(default=None, max_length=120),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The tables the caller may read, by name."""
    return controller.list_tables(db, employee, q=q, limit=limit, offset=offset)


@router.post("", response_model=TableRead, status_code=status.HTTP_201_CREATED)
@require_permission("data_tables:update")
def create_table(
    payload: TableCreate, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.create_table(db, payload, employee)


@router.get("/{table_id}", response_model=TableRead)
@require_permission(*REACH, mode="any")
def get_table(
    table_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.get_table(db, table_id, employee)


@router.patch("/{table_id}", response_model=TableRead)
@require_permission("data_tables:update")
def update_table(
    table_id: int, payload: TableUpdate,
    # the etag last read; required, and an older one is a 409
    if_match: Optional[str] = Header(default=None),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.update_table(db, table_id, payload, employee, if_match=if_match)


@router.delete("/{table_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_permission("data_tables:delete")
def delete_table(
    table_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Deletes the table and its rows."""
    controller.delete_table(db, table_id, employee)


@router.get("/{table_id}/rows", response_model=Page[RowRead])
@require_permission(*REACH, mode="any")
def list_rows(
    table_id: int,
    # column:op:value, repeatable; all must hold
    filter: list[CleanStr] = Query(default=[]),
    sort: CleanStr = Query(default="id", max_length=40),
    order: Literal["asc", "desc"] = "asc",
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.list_rows(
        db, table_id, employee, filters=filter, sort=sort, order=order, limit=limit, offset=offset
    )


@router.post("/{table_id}/rows", response_model=RowRead, status_code=status.HTTP_201_CREATED)
@require_permission(*REACH, mode="any")
def create_row(
    table_id: int, payload: RowWrite,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.create_row(db, table_id, payload, employee)


@router.get("/{table_id}/rows/{row_id}", response_model=RowRead)
@require_permission(*REACH, mode="any")
def get_row(
    table_id: int, row_id: int,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.get_row(db, table_id, row_id, employee)


@router.patch("/{table_id}/rows/{row_id}", response_model=RowRead)
@require_permission(*REACH, mode="any")
def update_row(
    table_id: int, row_id: int, payload: RowWrite,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.update_row(db, table_id, row_id, payload, employee)


@router.delete("/{table_id}/rows/{row_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_permission(*REACH, mode="any")
def delete_row(
    table_id: int, row_id: int,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    controller.delete_row(db, table_id, row_id, employee)
