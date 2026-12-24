from typing import Optional

from sqlalchemy.orm import Session

from common.dto import Page
from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import RowRead, RowWrite, TableCreate, TableRead, TableSummary, TableUpdate


def list_tables(
    db: Session, employee: EmployeePrincipal, *, q: Optional[str], limit: int, offset: int
) -> Page[TableSummary]:
    return service.list_tables(db, employee, q=q, limit=limit, offset=offset)


def create_table(db: Session, payload: TableCreate, employee: EmployeePrincipal) -> TableRead:
    return service.create_table(db, payload, employee)


def get_table(db: Session, table_id: int, employee: EmployeePrincipal) -> TableRead:
    return service.get_table(db, table_id, employee)


def update_table(
    db: Session, table_id: int, payload: TableUpdate, employee: EmployeePrincipal, *, if_match: Optional[str]
) -> TableRead:
    return service.update_table(db, table_id, payload, employee, if_match=if_match)


def delete_table(db: Session, table_id: int, employee: EmployeePrincipal) -> None:
    service.delete_table(db, table_id, employee)


def list_rows(
    db: Session, table_id: int, employee: EmployeePrincipal, *, filters: list[str], sort: str, order: str,
    limit: int, offset: int,
) -> Page[RowRead]:
    return service.list_rows(
        db, table_id, employee, filters=filters, sort=sort, order=order, limit=limit, offset=offset
    )


def get_row(db: Session, table_id: int, row_id: int, employee: EmployeePrincipal) -> RowRead:
    return service.get_row(db, table_id, row_id, employee)


def create_row(db: Session, table_id: int, payload: RowWrite, employee: EmployeePrincipal) -> RowRead:
    return service.create_row(db, table_id, payload.data, employee)


def update_row(db: Session, table_id: int, row_id: int, payload: RowWrite, employee: EmployeePrincipal) -> RowRead:
    return service.update_row(db, table_id, row_id, payload.data, employee)


def delete_row(db: Session, table_id: int, row_id: int, employee: EmployeePrincipal) -> None:
    service.delete_row(db, table_id, row_id, employee)
