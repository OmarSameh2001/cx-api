from typing import Literal, Optional

from fastapi import APIRouter, Depends, File, Form, Header, Query, Request, UploadFile, status
from fastapi.responses import Response
from sqlalchemy.orm import Session

from common import at_once, i18n
from common.decorator.permission import require_permission
from common.dto import CleanStr, Page
from config import FilesEnv
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee
from modules.imports.dto import ImportResult
from modules.imports.route import XLSX, read_upload

from . import controller
from .dto import (
    RowRead, RowWrite, TableCreate, TableRead, TableSummary, TableUpdate, TableUsage, VersionRead,
)

# The organisation is always the caller's, from the token.
router = APIRouter(prefix="/data-tables", tags=["data tables"])

# either lets a caller in; which tables and rows, the service decides
REACH = ("data_tables:read", "data_tables:update")
EXPORTS_PER_MINUTE = 10
IMPORTS_PER_MINUTE = FilesEnv.IMPORTS_PER_MINUTE


def _workbook(content: bytes, name: str) -> Response:
    return Response(
        content, media_type=XLSX,
        headers={"Content-Disposition": f'attachment; filename="{name}.xlsx"', "Cache-Control": "no-store"},
    )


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
    # go on although workflows use a column this removes or replaces
    confirm: bool = Query(default=False),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.update_table(db, table_id, payload, employee, if_match=if_match, confirm=confirm)


@router.delete("/{table_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_permission("data_tables:delete")
def delete_table(
    table_id: int,
    # go on although workflows use the table
    confirm: bool = Query(default=False),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Deletes the table and its rows. Not while another table links to it."""
    controller.delete_table(db, table_id, employee, confirm=confirm)


@router.get("/{table_id}/versions", response_model=Page[VersionRead])
@require_permission("data_tables:update")
def list_versions(
    table_id: int,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """What the table's definition was, the newest first."""
    return controller.list_versions(db, table_id, employee, limit=limit, offset=offset)


@router.get("/{table_id}/usage", response_model=TableUsage)
# for whoever may change or delete the table: others have no use for it
@require_permission("data_tables:update", "data_tables:delete", mode="any")
def usage(
    table_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The workflows that use the table; only how many without workflows:read."""
    return controller.usage(db, table_id, employee)


@router.get("/{table_id}/import/template")
@require_permission(*REACH, mode="any")
def import_template(
    table_id: int, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    content = controller.template(db, table_id, employee, i18n.request_locale(request))
    return _workbook(content, f"data-table-{table_id}-template")


@router.post("/{table_id}/import", response_model=ImportResult)
@require_permission(*REACH, mode="any")
def import_rows(
    table_id: int, request: Request,
    file: UploadFile = File(),
    commit: bool = Form(default=False),
    # the column, or "id", that says which row a line changes; none: every line is a new row
    key_column: Optional[CleanStr] = Form(default=None, max_length=40),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Without commit=true this is the preview; with it, a file without
    errors is saved whole."""
    with at_once.turn(employee.organisation_id, "import", rate=(f"data-table-import:{employee.id}", IMPORTS_PER_MINUTE)):
        return controller.import_rows(
            db, table_id, employee, data=read_upload(file), commit=commit, key_column=key_column or None,
            locale=i18n.request_locale(request),
        )


@router.get("/{table_id}/export")
@require_permission(*REACH, mode="any")
def export_rows(
    table_id: int, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Every row as a workbook that can be imported again."""
    with at_once.turn(employee.organisation_id, "export", rate=(f"data-table-export:{employee.id}", EXPORTS_PER_MINUTE)):
        content = controller.export_rows(db, table_id, employee, i18n.request_locale(request))
    return _workbook(content, f"data-table-{table_id}")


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
    # a label for each link, from the tables the caller may read
    expand: bool = Query(default=False),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.list_rows(
        db, table_id, employee, filters=filter, sort=sort, order=order, limit=limit, offset=offset, expand=expand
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
    expand: bool = Query(default=False),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.get_row(db, table_id, row_id, employee, expand=expand)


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
