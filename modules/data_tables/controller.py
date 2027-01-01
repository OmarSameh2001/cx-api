from typing import Optional

from sqlalchemy.orm import Session

from common.dto import Page
from modules.imports.controller import row_errors
from modules.imports.dto import ImportResult
from modules.auth.dto import EmployeePrincipal

from . import service, spreadsheets
from .dto import (
    RowRead, RowWrite, TableCreate, TableRead, TableSummary, TableUpdate, TableUsage, VersionRead,
)


def list_tables(
    db: Session, employee: EmployeePrincipal, *, q: Optional[str], limit: int, offset: int
) -> Page[TableSummary]:
    return service.list_tables(db, employee, q=q, limit=limit, offset=offset)


def create_table(db: Session, payload: TableCreate, employee: EmployeePrincipal) -> TableRead:
    return service.create_table(db, payload, employee)


def get_table(db: Session, table_id: int, employee: EmployeePrincipal) -> TableRead:
    return service.get_table(db, table_id, employee)


def update_table(
    db: Session, table_id: int, payload: TableUpdate, employee: EmployeePrincipal, *, if_match: Optional[str],
    confirm: bool,
) -> TableRead:
    return service.update_table(db, table_id, payload, employee, if_match=if_match, confirm=confirm)


def delete_table(db: Session, table_id: int, employee: EmployeePrincipal, *, confirm: bool) -> None:
    service.delete_table(db, table_id, employee, confirm=confirm)


def list_versions(
    db: Session, table_id: int, employee: EmployeePrincipal, *, limit: int, offset: int
) -> Page[VersionRead]:
    return service.list_versions(db, table_id, employee, limit=limit, offset=offset)


def usage(db: Session, table_id: int, employee: EmployeePrincipal) -> TableUsage:
    return service.usage(db, table_id, employee)


def template(db: Session, table_id: int, employee: EmployeePrincipal, locale: str) -> bytes:
    return spreadsheets.template(db, table_id, employee, locale)


def import_rows(
    db: Session, table_id: int, employee: EmployeePrincipal, *, data: bytes, commit: bool,
    key_column: Optional[str], locale: str,
) -> ImportResult:
    result, problems = spreadsheets.import_rows(
        db, table_id, employee, data=data, commit=commit, key_column=key_column
    )
    return result.model_copy(update={"errors": row_errors(problems, locale)})


def export_rows(db: Session, table_id: int, employee: EmployeePrincipal, locale: str) -> bytes:
    return spreadsheets.export(db, table_id, employee, locale)


def list_rows(
    db: Session, table_id: int, employee: EmployeePrincipal, *, filters: list[str], sort: str, order: str,
    limit: int, offset: int, expand: bool,
) -> Page[RowRead]:
    return service.list_rows(
        db, table_id, employee, filters=filters, sort=sort, order=order, limit=limit, offset=offset, expand=expand
    )


def get_row(db: Session, table_id: int, row_id: int, employee: EmployeePrincipal, *, expand: bool) -> RowRead:
    return service.get_row(db, table_id, row_id, employee, expand=expand)


def create_row(db: Session, table_id: int, payload: RowWrite, employee: EmployeePrincipal) -> RowRead:
    return service.create_row(db, table_id, payload.data, employee)


def update_row(db: Session, table_id: int, row_id: int, payload: RowWrite, employee: EmployeePrincipal) -> RowRead:
    return service.update_row(db, table_id, row_id, payload.data, employee)


def delete_row(db: Session, table_id: int, row_id: int, employee: EmployeePrincipal) -> None:
    service.delete_row(db, table_id, row_id, employee)
