from fastapi import APIRouter, BackgroundTasks, Depends, Request, status
from sqlalchemy.orm import Session

from common.decorator.permission import require_permission
from common.errors import AppError
from common.rate_limit import client_ip, count_failure, enforce, refuse_if_full
from config import PasswordsEnv as Env
from db import get_db, get_system_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller, service
from .dto import Accepted, ChangeRequest, Done, ForgotRequest, LinkSent, ResetRequest

router = APIRouter(prefix="/passwords", tags=["passwords"])


@router.post("/forgot", response_model=Accepted, status_code=status.HTTP_202_ACCEPTED)
def forgot(
    payload: ForgotRequest,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_system_db),
):
    """Public. Always the same 202: nothing says whether the email has an
    account. The email (if there is one) is made and sent after the answer."""
    ip = client_ip(request)
    enforce(f"pwd-forgot-ip:{ip}", Env.PASSWORD_FORGOTS_PER_HOUR_PER_IP, 3600)
    employee_id = service.find_for_forgot(db, str(payload.email))
    if employee_id is not None:
        background.add_task(service.send_reset_link_to, employee_id, ip)
    return Accepted()


@router.post("/reset", response_model=Done)
def reset(
    payload: ResetRequest, request: Request, background: BackgroundTasks, db: Session = Depends(get_system_db),
):
    """Public: the emailed link's token is the credential."""
    ip = client_ip(request)
    enforce(f"pwd-reset-ip:{ip}", Env.PASSWORD_RESETS_PER_MINUTE_PER_IP, 60)
    result = controller.reset(db, payload, ip)
    background.add_task(service.send_pending_emails)
    return result


@router.post("/change", response_model=Done)
def change(
    payload: ChangeRequest,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    window = Env.PASSWORD_CHANGE_FAILURE_WINDOW_MINUTES * 60
    key = f"pwd-change-fail:{employee.id}"
    refuse_if_full(key, Env.PASSWORD_CHANGE_FAILURES, window)
    try:
        result = controller.change(db, payload, employee, client_ip(request))
    except AppError as e:
        if e.code == "passwords.wrong_current":
            count_failure(key, Env.PASSWORD_CHANGE_FAILURES, window)
        raise
    background.add_task(service.send_pending_emails)
    return result


@router.post("/employees/{employee_id}/reset-link", response_model=LinkSent)
@require_permission("employees:update")
def send_reset_link(
    employee_id: int,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """Emails the employee a link to choose a new password, so nobody has to
    share one."""
    result = controller.send_reset_link(db, employee_id, employee, client_ip(request))
    background.add_task(service.send_pending_emails)
    return result


# the two calls a signed-out person makes (the rest need a session)
PUBLIC_PATTERNS = [r"/passwords/forgot", r"/passwords/reset"]
