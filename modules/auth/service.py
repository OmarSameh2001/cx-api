import hashlib
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from uuid import uuid4

import bcrypt
import jwt
from sqlalchemy.orm import Session

from common.errors import AppError
from config import AuthEnv
from modules.audit import service as audit
from modules.subscriptions import policy as subscription_policy
from modules.units.repository import get_descendant_unit_ids

from . import repository
from .dto import EmployeePrincipal


class AuthError(AppError):
    """A refused sign-in or session, by catalogue code (401 unless given)."""

    def __init__(self, code: str, status_code: int = 401, **params):
        super().__init__(status_code, code, **params)


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))
    except ValueError:
        return False


_dummy_hash: Optional[str] = None


def _burn_password_check(password: str) -> None:
    """Spends the same time as a real check, so how long a failed sign-in
    takes doesn't reveal whether the email has an account."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password("not-a-real-password")
    verify_password(password, _dummy_hash)


# a token without a lifetime would never expire
REQUIRED_CLAIMS = ["exp", "iat", "iss"]


def permission_signature(permissions, is_admin: bool) -> str:
    """A short fingerprint of what a role grants, carried in the access token
    (claim "ps") so a change to the role ends tokens issued before it."""
    text = ("admin|" if is_admin else "|") + ",".join(sorted(set(permissions)))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def verify_session(db: Session, payload: dict) -> Optional[date]:
    """Refuses an access token whose employee was deactivated or deleted,
    whose session was ended (sign-out, sign-out everywhere, pushed out by newer
    sign-ins), or whose organisation, role, permissions, unit or platform
    status changed since it was issued. One query, which also returns the
    organisation's subscription end date (None: no end) for the caller."""
    state = repository.session_state(db, int(payload.get("id")), str(payload.get("jti")))
    if state is None or not state["is_active"] or not state["session_open"]:
        raise AuthError("auth.session_ended")
    if (
        state["organisation_id"] != payload.get("organisation_id")
        or state["role_id"] != payload.get("role_id")
        or state["unit_id"] != payload.get("unit_id")
        or state["is_platform_admin"] != bool(payload.get("is_platform_admin"))
    ):
        raise AuthError("auth.session_ended")
    token_signature = payload.get("ps")
    if token_signature is not None and token_signature != permission_signature(
        state["permissions"], state["is_admin"]
    ):
        raise AuthError("auth.session_ended")
    return state.get("subscription_end")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _encode_access_token(claims: dict[str, Any]) -> str:
    iat = _now()
    payload = {
        **claims,
        "iss": AuthEnv.JWT_ISSUER,
        "iat": int(iat.timestamp()),
        "exp": int((iat + timedelta(minutes=AuthEnv.ACCESS_TOKEN_EXPIRE_MINUTES)).timestamp()),
        "typ": "access",
    }
    return jwt.encode(payload, AuthEnv.JWT_SECRET, algorithm=AuthEnv.JWT_ALGORITHM)


def decode_access_token(token: str) -> dict[str, Any]:
    payload = jwt.decode(
        token,
        AuthEnv.JWT_SECRET,
        algorithms=[AuthEnv.JWT_ALGORITHM],
        issuer=AuthEnv.JWT_ISSUER,
        options={"require": REQUIRED_CLAIMS},
    )
    if payload.get("typ") != "access":
        raise jwt.InvalidTokenError("Wrong token type")
    return payload


def _encode_refresh_token(
    principal_type: str,
    principal_id: int,
    user_agent: Optional[str],
    ip: Optional[str],
) -> tuple[str, str]:
    iat = _now()
    exp = iat + timedelta(days=AuthEnv.REFRESH_TOKEN_EXPIRE_DAYS)
    jti = uuid4().hex
    payload = {
        "iss": AuthEnv.JWT_ISSUER,
        "sub": f"{principal_type}:{principal_id}",
        "principal": principal_type,
        "id": principal_id,
        "jti": jti,
        "iat": int(iat.timestamp()),
        "exp": int(exp.timestamp()),
        "typ": "refresh",
        "user_agent": user_agent,
        "ip": ip,
    }
    token = jwt.encode(payload, AuthEnv.JWT_REFRESH_SECRET, algorithm=AuthEnv.JWT_ALGORITHM)
    return token, jti


def _decode_refresh_token(token: str) -> dict[str, Any]:
    payload = jwt.decode(
        token,
        AuthEnv.JWT_REFRESH_SECRET,
        algorithms=[AuthEnv.JWT_ALGORITHM],
        issuer=AuthEnv.JWT_ISSUER,
        options={"require": REQUIRED_CLAIMS},
    )
    if payload.get("typ") != "refresh":
        raise jwt.InvalidTokenError("Wrong token type")
    return payload


def _build_employee_claims(db: Session, employee) -> dict:
    permissions: list[str] = []
    role_name: Optional[str] = None
    is_admin: bool = False
    if employee.role_id is not None:
        role = repository.get_role_claims(db, employee.role_id)
        if role is not None:
            role_name, is_admin, permissions = role

    assigned_unit_ids: list[int] = []
    if employee.unit_id is not None:
        assigned_unit_ids = get_descendant_unit_ids(db, employee.unit_id)

    return {
        "principal": "employee",
        "id": employee.id,
        "sub": f"employee:{employee.id}",
        "organisation_id": employee.organisation_id,
        "role_id": employee.role_id,
        "role": role_name,
        "is_admin": is_admin,
        "is_platform_admin": bool(employee.is_platform_admin),
        "permissions": permissions,
        "ps": permission_signature(permissions, is_admin),
        "unit_id": employee.unit_id,
        "assigned_unit_ids": assigned_unit_ids,
        # the language saved on the account, for messages sent to them
        "locale": getattr(employee, "preferred_locale", None),
    }


def _issue_tokens(
    db: Session,
    *,
    principal_type: str,
    principal_id: int,
    base_claims: dict,
    user_agent: Optional[str],
    ip: Optional[str],
) -> tuple[str, str, int]:
    refresh_token, jti = _encode_refresh_token(principal_type, principal_id, user_agent, ip)
    repository.add_refresh_jti(db, principal_type, principal_id, jti)
    access_token = _encode_access_token({**base_claims, "jti": jti})
    expires_in = AuthEnv.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    return access_token, refresh_token, expires_in


def issue_session(
    db: Session,
    employee,
    *,
    user_agent: Optional[str],
    ip: Optional[str],
    method: str = "password",
):
    """Signs an active employee in: records it and issues the usual tokens.
    Every way of signing in ends here."""
    data = None if method == "password" else {"method": method}
    # saved by _issue_tokens' commit, with the new session
    audit.record(db, "auth.login", entity=employee, actor_id=employee.id, ip=ip, data=data)
    claims = _build_employee_claims(db, employee)
    access, refresh, expires_in = _issue_tokens(
        db,
        principal_type="employee",
        principal_id=employee.id,
        base_claims=claims,
        user_agent=user_agent,
        ip=ip,
    )
    return employee, claims, access, refresh, expires_in


def login_employee(
    db: Session, *, email: str, password: str, user_agent: Optional[str], ip: Optional[str]
):
    employee = repository.get_employee_by_email(db, email)
    if employee is None:
        _burn_password_check(password)
    if employee is None or not verify_password(password, employee.password):
        # never the email itself (personal data, and often a typo of a real one)
        record_failed_login(
            db, ip, employee, reason="unknown_account" if employee is None else "wrong_password"
        )
        raise AuthError("auth.invalid_credentials")
    if not employee.is_active:
        audit.record(db, "auth.login_blocked", entity=employee, actor_id=None, ip=ip)
        db.commit()
        raise AuthError("auth.account_disabled", status_code=403)

    return issue_session(db, employee, user_agent=user_agent, ip=ip)


def record_failed_login(
    db: Session, ip: Optional[str], employee, *, reason: str, method: Optional[str] = None
) -> None:
    """Saved at once: the request fails, so nothing else will commit it.
    Failures of every sign-in method count towards the same per-IP alert."""
    severity = audit.failed_login_severity(db, ip)
    data = {"reason": reason, **({"method": method} if method else {})}
    if employee is None:
        audit.record(db, "auth.login_failed", organisation_id=None, actor_id=None, ip=ip,
                     severity=severity, data=data)
    else:
        audit.record(db, "auth.login_failed", entity=employee, actor_id=None, ip=ip,
                     severity=severity, data=data)
    db.commit()


def current_session(db: Session, *, employee_id: int):
    employee = repository.get_employee_by_id(db, employee_id)
    if employee is None or not employee.is_active:
        raise AuthError("auth.account_unavailable")
    return employee, _build_employee_claims(db, employee)


def set_preferred_locale(db: Session, *, employee_id: int, locale: Optional[str]) -> Optional[str]:
    employee = repository.get_employee_by_id(db, employee_id)
    if employee is None or not employee.is_active:
        raise AuthError("auth.account_unavailable")
    employee.preferred_locale = locale
    db.commit()
    return locale


def refresh_session(
    db: Session,
    *,
    refresh_token: Optional[str],
    user_agent: Optional[str],
    ip: Optional[str],
) -> tuple[str, str, int]:
    if not refresh_token:
        raise AuthError("auth.missing_refresh_token")
    try:
        payload = _decode_refresh_token(refresh_token)
    except jwt.PyJWTError as e:
        raise AuthError("auth.invalid_refresh_token", error=e)

    jti = payload["jti"]
    principal_type = payload["principal"]
    principal_id = int(payload["id"])

    if not repository.remove_refresh_jti(db, principal_type, principal_id, jti):
        # a token that was already used (or revoked) is being shown again:
        # someone holds a copy. End every session of this account, so the
        # copy the thief got from the newest rotation stops working too.
        if principal_type == "employee":
            repository.clear_refresh_jtis(db, principal_type, principal_id)
        raise AuthError("auth.refresh_revoked")

    if principal_type == "employee":
        employee = repository.get_employee_by_id(db, principal_id)
        if employee is None or not employee.is_active:
            raise AuthError("auth.account_unavailable")
        base_claims = _build_employee_claims(db, employee)
    else:
        raise AuthError("auth.unknown_principal")

    return _issue_tokens(
        db,
        principal_type=principal_type,
        principal_id=principal_id,
        base_claims=base_claims,
        user_agent=user_agent,
        ip=ip,
    )


def logout(db: Session, *, refresh_token: Optional[str]) -> int:
    if not refresh_token:
        return 0
    try:
        payload = _decode_refresh_token(refresh_token)
    except jwt.PyJWTError:
        return 0
    principal_id = int(payload["id"])
    if payload["principal"] == "employee":
        employee = repository.get_employee_by_id(db, principal_id)
        if employee is not None:
            # saved only if the session is really revoked (that commits)
            audit.record(db, "auth.logout", entity=employee, actor_id=employee.id)
    return repository.remove_refresh_jti(db, payload["principal"], principal_id, payload["jti"])


def logout_all(db: Session, *, principal_type: str, principal_id: int) -> int:
    if principal_type == "employee":
        employee = repository.get_employee_by_id(db, principal_id)
        if employee is not None:
            audit.record(db, "auth.logout_all", entity=employee, actor_id=employee.id)
    return repository.clear_refresh_jtis(db, principal_type, principal_id)


def organisation_ended(db: Session, organisation_id: int) -> bool:
    """Its subscription is over: nothing is done in its name."""
    from modules.organisations.model import Organisation

    organisation = db.get(Organisation, organisation_id)
    return organisation is None or subscription_policy.is_expired(organisation.subscription_end)


def principal_of(db: Session, employee_id: int, organisation_id: int) -> Optional[EmployeePrincipal]:
    """Somebody as they are now, for a job that works as them: their role,
    permissions and units are read from the database, as at a sign-in. None
    when they couldn't sign in. It opens no session and makes no token."""
    employee = repository.get_employee_by_id(db, employee_id)
    if employee is None or employee.organisation_id != organisation_id or not employee.is_active:
        return None
    if organisation_ended(db, organisation_id):
        return None
    return EmployeePrincipal(**_build_employee_claims(db, employee), jti="job")
