from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.orm import Session

from common.decorator.permission import require_permission
from common.rate_limit import enforce
from config import ConnectorsEnv
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import (
    ConnectionCheck,
    ConnectionCreate,
    ConnectionRead,
    ConnectionUpdate,
    LinkRead,
    ProviderInfo,
)

# The organisation is always the caller's, from the token. The credential is
# stored encrypted and never returned.
router = APIRouter(prefix="/connectors", tags=["connectors"])


@router.get("/providers", response_model=list[ProviderInfo])
@require_permission("connectors:read")
def providers(employee: EmployeePrincipal = Depends(current_employee)):
    """The outside systems that can be connected, and each one's settings."""
    return controller.providers()


@router.get("", response_model=list[ConnectionRead])
@require_permission("connectors:read")
def list_connections(db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    """The organisation's connections, with how many responses are waiting, sent or failed."""
    return controller.list_connections(db, employee)


@router.post("", response_model=ConnectionRead, status_code=status.HTTP_201_CREATED)
@require_permission("connectors:create")
def create_connection(
    payload: ConnectionCreate, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The address must be https and public. From now on each customer's response to the
    forms it covers is sent."""
    return controller.create_connection(db, payload, employee)


@router.patch("/{connection_id}", response_model=ConnectionRead)
@require_permission("connectors:update")
def update_connection(
    connection_id: int, payload: ConnectionUpdate, db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.update_connection(db, connection_id, payload, employee)


@router.delete("/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_permission("connectors:delete")
def delete_connection(connection_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    controller.delete_connection(db, connection_id, employee)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{connection_id}/test", response_model=ConnectionCheck)
@require_permission("connectors:update")
def test_connection(connection_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    """Signs in with the stored credential. A refusal comes back as ok false with its reason."""
    enforce(f"connector-test:{employee.id}", ConnectorsEnv.CONNECTORS_TESTS_PER_MINUTE, 60)
    return controller.test_connection(db, connection_id, employee)


@router.get("/{connection_id}/links", response_model=list[LinkRead])
@require_permission("connectors:read")
def list_links(
    connection_id: int,
    status: Optional[Literal["pending", "sending", "sent", "failed", "skipped"]] = None,
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The latest responses on their way to this connection."""
    return controller.list_links(db, connection_id, employee, status, limit)


@router.post("/{connection_id}/links/{link_id}/retry", response_model=LinkRead)
@require_permission("connectors:update")
def retry_link(
    connection_id: int, link_id: int, db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """Sends a failed response again."""
    return controller.retry_link(db, connection_id, link_id, employee)
