from typing import Optional

from sqlalchemy import any_, event, func, literal, select
from sqlalchemy.orm import Session

from config import AuthEnv
from modules.employees.model import Employee
from modules.organisations.model import Organisation
from modules.roles.model import Permission, Role, RolePermission


@event.listens_for(Employee.is_active, "set")
def _deactivation_ends_sessions(target, value, oldvalue, initiator) -> None:
    """Deactivating an employee ends every session they have, wherever it is
    done, so reactivating them later doesn't revive old refresh tokens."""
    if value is False:
        target.refresh_tokens = []


def session_state(db: Session, employee_id: int, jti: str) -> Optional[dict]:
    """What an access token must still match, in one query: the employee's
    live flags, whether the token's session (its jti) is still open, and the
    permissions of their role as they are now. None if there is no such
    employee."""
    stmt = session_statement(employee_id, jti)
    row = db.execute(stmt).first()
    if row is None:
        return None
    return {
        "is_active": row.is_active,
        "organisation_id": row.organisation_id,
        "role_id": row.role_id,
        "unit_id": row.unit_id,
        "is_platform_admin": bool(row.is_platform_admin),
        "session_open": bool(row.session_open),
        "is_admin": bool(row.is_system),
        # the organisation's last day (None: no end), read in the same query
        "subscription_end": row.subscription_end,
        "permissions": [p for p in (row.permissions or []) if p is not None],
    }


def session_statement(employee_id: int, jti: str):
    perm = Permission.resource + ":" + Permission.action
    return (
        select(
            Employee.is_active,
            Employee.organisation_id,
            Employee.role_id,
            Employee.unit_id,
            Employee.is_platform_admin,
            (literal(jti) == any_(Employee.refresh_tokens)).label("session_open"),
            Role.is_system,
            Organisation.subscription_end,
            func.array_agg(perm).label("permissions"),
        )
        .select_from(Employee)
        .outerjoin(Role, Role.id == Employee.role_id)
        .outerjoin(Organisation, Organisation.id == Employee.organisation_id)
        .outerjoin(RolePermission, RolePermission.role_id == Role.id)
        .outerjoin(Permission, Permission.id == RolePermission.permission_id)
        .where(Employee.id == employee_id)
        .group_by(Employee.id, Role.id, Organisation.id)
    )


def get_employee_by_email(db: Session, email: str) -> Optional[Employee]:
    """The account for a sign-in email, ignoring case (people type
    "Ali@x.com" for "ali@x.com"). An exact match wins; otherwise a
    case-insensitive one counts only if it's the only one."""
    email = email.strip()
    exact = db.execute(select(Employee).where(Employee.email == email)).scalar_one_or_none()
    if exact is not None:
        return exact
    matches = list(
        db.execute(
            select(Employee).where(func.lower(Employee.email) == email.lower()).limit(2)
        ).scalars()
    )
    return matches[0] if len(matches) == 1 else None


def get_employee_by_id(db: Session, employee_id: int) -> Optional[Employee]:
    return db.get(Employee, employee_id)


def get_role_claims(db: Session, role_id: int) -> Optional[tuple[str, bool, list[str]]]:
    """(name, is_system, ["resource:action", ...]) for the token, in one
    query; None if the role doesn't exist."""
    stmt = (
        select(Role.name, Role.is_system, Permission.resource, Permission.action)
        .outerjoin(RolePermission, RolePermission.role_id == Role.id)
        .outerjoin(Permission, Permission.id == RolePermission.permission_id)
        .where(Role.id == role_id)
        .order_by(RolePermission.id)
    )
    rows = db.execute(stmt).all()
    if not rows:
        return None
    permissions = [f"{r.resource}:{r.action}" for r in rows if r.resource is not None]
    return rows[0].name, rows[0].is_system, permissions


def _principal(db: Session, principal_type: str, principal_id: int, *, lock: bool = False):
    """The account row. With lock, it's locked until the commit and read
    fresh, so two sign-ins or refreshes at the same moment change the
    session list one after the other instead of overwriting each other."""
    if principal_type == "employee":
        if lock:
            return db.get(Employee, principal_id, with_for_update=True, populate_existing=True)
        return db.get(Employee, principal_id)
    return None


def add_refresh_jti(db: Session, principal_type: str, principal_id: int, jti: str) -> None:
    row = _principal(db, principal_type, principal_id, lock=True)
    if row is None:
        return
    tokens = [*(row.refresh_tokens or []), jti]
    row.refresh_tokens = tokens[-AuthEnv.MAX_REFRESH_TOKENS_PER_USER:]
    db.commit()


def has_refresh_jti(db: Session, principal_type: str, principal_id: int, jti: str) -> bool:
    row = _principal(db, principal_type, principal_id)
    return bool(row and jti in (row.refresh_tokens or []))


def remove_refresh_jti(db: Session, principal_type: str, principal_id: int, jti: str) -> int:
    row = _principal(db, principal_type, principal_id, lock=True)
    if row is None:
        return 0
    current = row.refresh_tokens or []
    if jti not in current:
        return 0
    row.refresh_tokens = [t for t in current if t != jti]
    db.commit()
    return 1


def clear_refresh_jtis(db: Session, principal_type: str, principal_id: int) -> int:
    row = _principal(db, principal_type, principal_id, lock=True)
    if row is None:
        return 0
    count = len(row.refresh_tokens or [])
    row.refresh_tokens = []
    db.commit()
    return count
