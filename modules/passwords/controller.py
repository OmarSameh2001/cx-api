from typing import Optional

from sqlalchemy.orm import Session

from modules.auth.dto import EmployeePrincipal
from modules.employees import service as employees

from . import service
from .dto import ChangeRequest, Done, LinkSent, ResetRequest


def reset(db: Session, payload: ResetRequest, ip: Optional[str]) -> Done:
    revoked = service.reset(db, token=payload.token, password=payload.password, ip=ip)
    return Done(revoked=revoked)


def change(db: Session, payload: ChangeRequest, employee: EmployeePrincipal, ip: Optional[str]) -> Done:
    revoked = service.change(
        db, employee_id=employee.id, jti=employee.jti, current_password=payload.current_password,
        new_password=payload.new_password, ip=ip,
    )
    return Done(revoked=revoked)


def send_reset_link(db: Session, employee_id: int, actor: EmployeePrincipal, ip: Optional[str]) -> LinkSent:
    # the same checks as editing the account: their organisation and units,
    # and nobody stronger than the admin
    employee = employees.employee_for_edit(db, employee_id, actor)
    service.send_admin_link(db, employee, actor_id=actor.id, ip=ip)
    return LinkSent()
