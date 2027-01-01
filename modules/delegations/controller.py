from typing import Optional

from sqlalchemy.orm import Session

from common.dto import Page
from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import DelegationCreate, DelegationRead, NamedRef


def list_delegations(
    db: Session, employee: EmployeePrincipal, *, everyone: bool, ended: bool, limit: int, offset: int
) -> Page[DelegationRead]:
    return service.list_delegations(db, employee, everyone=everyone, ended=ended, limit=limit, offset=offset)


def list_workflows(db: Session, employee: EmployeePrincipal, *, employee_id: Optional[int]) -> list[NamedRef]:
    return service.list_workflows(db, employee, employee_id=employee_id)


def create(db: Session, payload: DelegationCreate, employee: EmployeePrincipal) -> DelegationRead:
    return service.create(db, payload, employee)


def end(db: Session, delegation_id: int, employee: EmployeePrincipal) -> DelegationRead:
    return service.end(db, delegation_id, employee)
