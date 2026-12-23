"""Forgotten and changed passwords.

- Nothing about "forgot password" says whether an account exists: the same
  202 comes back, and the work (which differs) runs after the answer.
- The emailed link holds a signed token: employee id, expiry (1 hour) and a
  fingerprint of the account's current password hash and is_active flag. Once
  the password changes (the link was used, or the person changed it another
  way) or the account is disabled, the fingerprint no longer matches, so the
  link is single-use without storing anything. It is signed with its own
  key and purpose, so it is never accepted as an access token (and the other
  way round).
- Setting a password ends the account's sessions: refresh tokens are cleared
  and the per-request session check kills the access tokens.
"""

import time
from typing import Optional

from loguru import logger
from sqlalchemy.orm import Session

from common.errors import AppError
from common.rate_limit import limiter
from common.services import signing
from config import PasswordsEnv as Env
from modules.audit import service as audit
from modules.auth import repository as auth_repository
from modules.auth.service import hash_password, verify_password
from modules.employees import repository as employees_repository
from modules.employees.model import Employee
from modules.notifications import service as notifications

from . import repository

PURPOSE = "password-reset"
MIN_PASSWORD_LENGTH = 8  # the sign-in page refuses shorter ones, so a shorter new password could never be used
MAX_PASSWORD_BYTES = 72  # what bcrypt can hash


# --- the token ----------------------------------------------------------------------


def _fingerprint(employee: Employee) -> str:
    return signing.keyed_hash(
        Env.PASSWORD_RESET_SECRET, f"{employee.id}|{employee.password}|{bool(employee.is_active)}"
    )[:32]


def make_token(employee: Employee, *, now: Optional[float] = None) -> str:
    expires = int((now if now is not None else time.time()) + Env.PASSWORD_RESET_TOKEN_MINUTES * 60)
    return signing.sign(
        {"e": employee.id, "f": _fingerprint(employee)},
        purpose=PURPOSE, secret=Env.PASSWORD_RESET_SECRET, expires_at=expires,
    )


def _employee_of(db: Session, token: str) -> Employee:
    """The (locked) employee a valid, unused token is for. One answer for
    every kind of failure, so it says nothing about why."""
    body = signing.verify(token, purpose=PURPOSE, secret=Env.PASSWORD_RESET_SECRET)
    employee_id = body.get("e") if body else None
    if not isinstance(employee_id, int) or isinstance(employee_id, bool):
        raise AppError(400, "passwords.invalid_token")
    employee = repository.get_locked(db, employee_id)
    if (
        employee is None
        or not employee.is_active
        or body.get("f") != _fingerprint(employee)
    ):
        db.rollback()  # release the lock
        raise AppError(400, "passwords.invalid_token")
    return employee


def check_new_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AppError(422, "passwords.too_short", min=MIN_PASSWORD_LENGTH)
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise AppError(422, "passwords.too_long", max=MAX_PASSWORD_BYTES)


# --- emails -------------------------------------------------------------------------


def _name(employee: Employee) -> str:
    return employee.first_name or ""


def _queue_reset_email(db: Session, employee: Employee) -> None:
    """Queues the link in the employee's own language (their saved one, else
    the app's default). Does not commit."""
    token = make_token(employee)
    notifications.notify(
        db, organisation_id=employee.organisation_id, recipient_ids=[employee.id],
        template="password.reset", channels=("email",),
        params={"name": _name(employee), "minutes": Env.PASSWORD_RESET_TOKEN_MINUTES},
        link=f"/reset-password?token={token}",
    )


def _queue_changed_email(db: Session, employee: Employee) -> None:
    notifications.notify(
        db, organisation_id=employee.organisation_id, recipient_ids=[employee.id],
        template="password.changed", channels=("email",), params={"name": _name(employee)},
    )


def send_pending_emails() -> None:
    """Sends what was just queued, instead of waiting for the next worker
    run. A failure stays queued for the worker to retry."""
    from db import system_session

    try:
        with system_session() as db:
            notifications.deliver_due(db, limit=10)
    except Exception:
        logger.exception("password emails: sending failed, the worker will retry")


# --- forgot -------------------------------------------------------------------------


def find_for_forgot(db: Session, email: str) -> Optional[int]:
    """The id of the active employee with this email, if any. Only counts
    the ask against the email's own limit: over it, nothing is sent (and
    nothing says so)."""
    email = email.strip().lower()
    if limiter.hit(f"pwd-forgot-email:{email}", Env.PASSWORD_FORGOTS_PER_HOUR_PER_EMAIL, 3600) is not None:
        return None
    employee = auth_repository.get_employee_by_email(db, email)
    employee_id = employee.id if employee is not None and employee.is_active else None
    # Give the connection back now: the request's session stays open until the
    # background task is done, and that task needs a connection of its own.
    db.rollback()
    return employee_id


def send_reset_link_to(employee_id: int, ip: Optional[str]) -> None:
    """The part of "forgot password" that differs for a real account, run
    after the answer was sent. Its own session; never raises."""
    from db import system_session

    try:
        with system_session() as db:
            employee = employees_repository.get_employee(db, employee_id)
            if employee is None or not employee.is_active:
                return
            _queue_reset_email(db, employee)
            audit.record(db, "auth.password_reset_requested", entity=employee, actor_id=None, ip=ip)
            db.commit()
            notifications.deliver_due(db, limit=10)
    except Exception:
        logger.exception("password reset link for employee {} failed", employee_id)


def send_admin_link(db: Session, employee: Employee, *, actor_id: int, ip: Optional[str]) -> None:
    """An admin asks for the link to be emailed to an employee (who alone
    reads it). The caller has checked the admin may edit that account."""
    if not employee.is_active:
        raise AppError(409, "passwords.account_inactive")
    if limiter.hit(
        f"pwd-admin-link:{employee.id}", Env.PASSWORD_ADMIN_LINKS_PER_HOUR_PER_EMPLOYEE, 3600
    ) is not None:
        raise AppError(429, "passwords.link_limit")
    _queue_reset_email(db, employee)
    audit.record(db, "auth.password_reset_link_sent", entity=employee, actor_id=actor_id, ip=ip)
    db.commit()


# --- reset and change ---------------------------------------------------------------


def reset(db: Session, *, token: str, password: str, ip: Optional[str]) -> int:
    """Sets the password a valid link was made for and ends every session of
    the account. Returns how many sessions ended."""
    check_new_password(password)
    employee = _employee_of(db, token)
    revoked = repository.set_password(employee, hash_password(password))
    audit.record(db, "auth.password_reset", entity=employee, actor_id=employee.id, ip=ip,
                 data={"sessions_ended": revoked})
    _queue_changed_email(db, employee)
    db.commit()
    return revoked


def change(
    db: Session, *, employee_id: int, jti: str, current_password: str, new_password: str, ip: Optional[str]
) -> int:
    """A signed-in employee changes their own password. Their other sessions
    end; this one goes on. Returns how many ended."""
    check_new_password(new_password)
    employee = repository.get_locked(db, employee_id)
    if employee is None or not employee.is_active:
        db.rollback()
        raise AppError(401, "auth.account_unavailable")
    if not verify_password(current_password, employee.password):
        db.rollback()
        raise AppError(400, "passwords.wrong_current")
    if verify_password(new_password, employee.password):
        db.rollback()
        raise AppError(400, "passwords.same_password")
    revoked = repository.set_password(employee, hash_password(new_password), keep_jti=jti)
    audit.record(db, "auth.password_changed", entity=employee, actor_id=employee.id, ip=ip,
                 data={"sessions_ended": revoked})
    _queue_changed_email(db, employee)
    db.commit()
    return revoked
