from typing import Optional

from sqlalchemy.orm import Session

from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import (
    ConnectionCheck,
    ConnectionCreate,
    ConnectionRead,
    ConnectionUpdate,
    LinkRead,
    ProviderInfo,
)


def providers() -> list[ProviderInfo]:
    return service.provider_infos()


def list_connections(db: Session, employee: EmployeePrincipal) -> list[ConnectionRead]:
    return service.list_connections(db, employee)


def create_connection(db: Session, payload: ConnectionCreate, employee: EmployeePrincipal) -> ConnectionRead:
    return service.create_connection(db, payload, employee)


def update_connection(db: Session, connection_id: int, payload: ConnectionUpdate, employee: EmployeePrincipal) -> ConnectionRead:
    return service.update_connection(db, connection_id, payload, employee)


def delete_connection(db: Session, connection_id: int, employee: EmployeePrincipal) -> None:
    service.delete_connection(db, connection_id, employee)


def test_connection(db: Session, connection_id: int, employee: EmployeePrincipal) -> ConnectionCheck:
    return service.test_connection(db, connection_id, employee)


def list_links(db: Session, connection_id: int, employee: EmployeePrincipal, status: Optional[str], limit: int) -> list[LinkRead]:
    return [LinkRead.model_validate(r) for r in service.list_links(db, connection_id, employee, status=status, limit=limit)]


def retry_link(db: Session, connection_id: int, link_id: int, employee: EmployeePrincipal) -> LinkRead:
    return service.retry_link(db, connection_id, link_id, employee)
