from typing import Optional

from sqlalchemy.orm import Session

from modules.employees.model import Employee


def get_locked(db: Session, employee_id: int) -> Optional[Employee]:
    """The account, read fresh and locked until the commit, so two resets of
    one account (or a reset and a sign-in) happen one after the other."""
    return db.get(Employee, employee_id, with_for_update=True, populate_existing=True)


def set_password(employee: Employee, password_hash: str, *, keep_jti: Optional[str] = None) -> int:
    """Saves the new hash and ends the account's sessions (all of them, or
    all but `keep_jti`). Returns how many ended. The caller commits."""
    current = list(employee.refresh_tokens or [])
    kept = [t for t in current if keep_jti is not None and t == keep_jti]
    employee.password = password_hash
    employee.refresh_tokens = kept
    return len(current) - len(kept)
