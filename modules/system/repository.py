"""What the health page asks the database. All of it only reads."""

from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Union

from sqlalchemy import func, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from modules.workflows.model import WorkflowInstance

# owned tables ignore their policies, unless FORCE is on
_LOGIN = text("""
SELECT r.rolsuper OR r.rolbypassrls AS ignores_policies,
       (SELECT count(*) FROM pg_class c
        WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p') AND c.relrowsecurity) AS secured,
       (SELECT count(*) FROM pg_class c
        WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p') AND c.relrowsecurity
          AND NOT c.relforcerowsecurity AND pg_has_role(current_user, c.relowner, 'USAGE')) AS owned
FROM pg_roles r WHERE r.rolname = current_user
""")


@dataclass(frozen=True)
class Login:
    ignores_policies: bool  # a superuser, or one with BYPASSRLS
    secured: int  # tables with row-level security on
    owned: int  # of those, the ones this login owns


def limit_time(db: Union[Connection, Session], milliseconds: int) -> None:
    """For each query of this transaction."""
    db.execute(text(f"SET LOCAL statement_timeout = {int(milliseconds)}"))


def ping(db: Union[Connection, Session]) -> None:
    db.execute(text("SELECT 1"))


def login(db: Connection) -> Login:
    row = db.execute(_LOGIN).one()
    return Login(bool(row.ignores_policies), row.secured, row.owned)


def database_revisions(db: Session) -> Optional[list[str]]:
    """The migrations the database is at, or None when this login may not read
    that (it's the tables' owner's)."""
    readable = db.execute(text(
        "SELECT has_table_privilege(to_regclass('public.alembic_version')::oid, 'SELECT')"
    )).scalar()
    if not readable:
        return None
    return sorted(db.execute(text("SELECT version_num FROM public.alembic_version")).scalars())


def stopped_workflows_since(db: Session, cutoff: datetime) -> int:
    return db.scalar(
        select(func.count()).select_from(WorkflowInstance)
        .where(WorkflowInstance.status == "failed", WorkflowInstance.finished_at >= cutoff)
    ) or 0


def waiting_workflows(db: Session) -> int:
    return db.scalar(
        select(func.count()).select_from(WorkflowInstance).where(WorkflowInstance.status == "waiting")
    ) or 0
