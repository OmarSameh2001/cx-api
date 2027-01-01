from typing import Optional

from sqlalchemy.orm import Session

from common.dto import Page
from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import InstancePath, InstanceRead, InstanceSummary, StuckInstance


def list_instances(
    db: Session, employee: EmployeePrincipal, locale: str, *, status: Optional[str], workflow_id: Optional[int],
    limit: int, offset: int,
) -> Page[InstanceSummary]:
    return service.list_instances(
        db, employee, locale, status=status, workflow_id=workflow_id, limit=limit, offset=offset
    )


def list_stuck(
    db: Session, employee: EmployeePrincipal, locale: str, *, limit: int, offset: int
) -> Page[StuckInstance]:
    return service.list_stuck(db, employee, locale, limit=limit, offset=offset)


def get_instance(db: Session, instance_id: int, employee: EmployeePrincipal, locale: str) -> InstanceRead:
    return service.get_instance(db, instance_id, employee, locale)


def get_path(db: Session, instance_id: int, employee: EmployeePrincipal) -> InstancePath:
    return service.get_path(db, instance_id, employee)


def cancel(db: Session, instance_id: int, employee: EmployeePrincipal, locale: str) -> InstanceRead:
    return service.cancel(db, instance_id, employee, locale)


def retry(db: Session, instance_id: int, employee: EmployeePrincipal, locale: str) -> InstanceRead:
    return service.retry(db, instance_id, employee, locale)
