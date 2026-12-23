from typing import Iterator

from fastapi import Depends
from sqlalchemy.orm import Session

from common.errors import AppError
from db import get_db, system_session
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee


def platform_admin(
    employee: EmployeePrincipal = Depends(current_employee),
) -> EmployeePrincipal:
    """Dependency for platform administration: organisations, tenants and the
    permission catalogue. Checks Employee.is_platform_admin (carried in the
    token), never a role permission.

    Usage:
        @router.post("/organisations")
        def create_organisation(..., employee=Depends(platform_admin)): ...
    """
    if not employee.is_platform_admin:
        raise AppError(403, "auth.platform_admin_required")
    return employee


def platform_admin_db(_: EmployeePrincipal = Depends(platform_admin)) -> Iterator[Session]:
    """The session of an endpoint only platform admins may call: it sees every
    organisation. Anyone else is refused before it's opened."""
    with system_session() as db:
        yield db


def db_for_caller(
    employee: EmployeePrincipal = Depends(current_employee), db: Session = Depends(get_db),
) -> Iterator[Session]:
    """The session of an endpoint where a platform admin may also reach other
    organisations: theirs sees every organisation, and everyone else gets the
    ordinary one, limited to their own."""
    if not employee.is_platform_admin:
        yield db
        return
    with system_session() as system_db:
        yield system_db
