"""Is every organisation's data closed to the others in the database?
`python scripts.py db:rls-check` (T3.2.5).

It looks at how the tables and `cx_app` are set up, then reads as `cx_app`:
for each organisation it must see exactly the rows the tables' owner counts
for it, and with no organisation set, none at all.

It only reads. The transaction is read-only, so Postgres itself refuses a
write, and it's always rolled back.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Mapping, Optional, Sequence

from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from common.db_scope import organisation_scope
from db import SystemSession
from migrations import rls

# file_limits: every organisation also reads the platform's defaults, which
# belong to none
SHARED_ROWS = {"file_limits"}
# policies add up, so any other one can only let in more
POLICIES = {"file_limits": {rls.POLICY, "cx_platform_default"}}
# Supabase's own API in front of the database works as these; the app doesn't use it
API_ROLES = ("anon", "authenticated")

# table -> organisation -> how many of its rows were visible
Counts = Mapping[str, Mapping[Optional[int], int]]


@dataclass(frozen=True)
class Table:
    name: str
    has_organisation: bool  # an organisation_id column
    secured: bool  # row-level security is on
    owned: bool  # by cx_app or a role it's a member of
    readable: bool  # cx_app may select from it
    writable: bool = False  # cx_app may insert, update or delete
    policies: Mapping[str, Sequence[str]] = field(default_factory=dict)  # name -> roles
    loose: Sequence[str] = ()  # policies that let in writes they wouldn't show

    @property
    def holds_organisations(self) -> bool:
        return self.has_organisation or self.name == "organisations" or self.name in rls.PARENTS


@dataclass
class Report:
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# --- what counts as a problem ---------------------------------------------------------------


def setup_problems(tables: Sequence[Table], bypassing: Sequence[str]) -> list[str]:
    """`bypassing`: the roles that ignore policies and that cx_app is, or is a
    member of."""
    found = [f"{rls.APP} ignores every policy, through the role {role}" for role in bypassing]
    for table in tables:
        if table.owned:
            found.append(f"{table.name}: {rls.APP} owns it, so its policies don't apply")
        if table.holds_organisations:
            if not table.secured:
                found.append(f"{table.name}: row-level security is off")
            if not table.policies:
                found.append(f"{table.name}: no policy")
        elif table.readable and table.name not in rls.SHARED:
            found.append(f"{table.name}: {rls.APP} can read it, and no policy says whose rows it may see")
        elif table.writable:
            found.append(f"{table.name}: {rls.APP} can change it, and no policy says whose rows it may change")
        for policy, roles in table.policies.items():
            if list(roles) != [rls.APP]:
                found.append(f"{table.name}: policy {policy} is for {', '.join(roles)}, not only {rls.APP}")
            elif policy not in POLICIES.get(table.name, {rls.POLICY}):
                found.append(f"{table.name}: policy {policy} isn't one of ours")
        for policy in table.loose:
            found.append(f"{table.name}: policy {policy} doesn't hold writes to the rows it shows")
    return found


def api_role_problems(open_to: Mapping[str, Sequence[str]]) -> list[str]:
    """`open_to`: the tables and functions each of Supabase's API roles has any right on."""
    return [
        f"{role}, a role of Supabase's own API, still has rights on {len(names)} public table(s) or function(s): "
        f"{', '.join(names[:5])}{'...' if len(names) > 5 else ''}"
        for role, names in sorted(open_to.items()) if names
    ]


def unscoped_problems(seen: Counts) -> list[str]:
    """What cx_app saw with no organisation set."""
    return [
        f"{table}: {sum(rows.values())} row(s) visible with no organisation set"
        for table, rows in sorted(seen.items()) if sum(rows.values())
    ]


def scoped_problems(organisation_id: int, seen: Counts, expected: Counts) -> list[str]:
    """What cx_app saw working for one organisation, against what there is."""
    found = []
    for table in sorted({*seen, *expected}):
        rows = seen.get(table, {})
        others = sum(
            count for owner, count in rows.items()
            if owner != organisation_id and not (owner is None and table in SHARED_ROWS)
        )
        if others:
            found.append(f"{table}: organisation {organisation_id} sees {others} row(s) that aren't its own")
        own, there_are = rows.get(organisation_id, 0), expected.get(table, {}).get(organisation_id, 0)
        if own != there_are:
            found.append(f"{table}: organisation {organisation_id} sees {own} of its {there_are} row(s)")
    return found


# --- reading --------------------------------------------------------------------------------

READ_ONLY = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"

# views too: one owned by postgres reads past the policies of its tables
_TABLES = f"""
SELECT c.relname AS name,
       EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid = c.oid
               AND a.attname = 'organisation_id' AND NOT a.attisdropped) AS has_organisation,
       c.relrowsecurity AS secured,
       pg_has_role('{rls.APP}', c.relowner, 'MEMBER') AS owned,
       has_table_privilege('{rls.APP}', c.oid, 'SELECT') AS readable,
       has_table_privilege('{rls.APP}', c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE') AS writable
FROM pg_class c
WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm')
ORDER BY c.relname
"""
_POLICIES = """
SELECT tablename::text AS name, policyname::text AS policy, roles::text[] AS roles,
       cmd <> 'SELECT' AND with_check IS DISTINCT FROM qual AS loose
FROM pg_policies WHERE schemaname = 'public'
"""
_BYPASSING = f"""
SELECT rolname::text FROM pg_roles
WHERE (rolbypassrls OR rolsuper) AND pg_has_role('{rls.APP}', oid, 'MEMBER')
"""
# no rows where the roles don't exist: any Postgres but Supabase's. Functions
# too: Postgres lets everyone run a new one, so the migration that adds one has
# to REVOKE ALL ON FUNCTION ... FROM PUBLIC, anon, authenticated
_API_ROLES = f"""
SELECT r.rolname::text AS role, c.relname::text AS name
FROM pg_roles r CROSS JOIN pg_class c
WHERE r.rolname IN ({", ".join(f"'{role}'" for role in API_ROLES)})
  AND c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND (has_table_privilege(r.oid, c.oid, 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
       OR has_any_column_privilege(r.oid, c.oid, 'SELECT, INSERT, UPDATE, REFERENCES'))
UNION ALL
SELECT r.rolname::text, p.proname::text || '()'
FROM pg_roles r CROSS JOIN pg_proc p
WHERE r.rolname IN ({", ".join(f"'{role}'" for role in API_ROLES)})
  AND p.pronamespace = 'public'::regnamespace AND has_function_privilege(r.oid, p.oid, 'EXECUTE')
ORDER BY name
"""


def counts_sql(tables: Sequence[str]) -> str:
    return "\nUNION ALL\n".join(
        f"SELECT '{table}' AS name, organisation_id, count(*) AS visible "
        f"FROM (SELECT {rls.owner_of(table)} AS organisation_id FROM public.{table}) AS seen GROUP BY organisation_id"
        for table in tables
    )


def _tables(db: Session) -> list[Table]:
    policies: dict[str, dict[str, list[str]]] = defaultdict(dict)
    loose: dict[str, list[str]] = defaultdict(list)
    for row in db.execute(text(_POLICIES)):
        policies[row.name][row.policy] = row.roles
        if row.loose:
            loose[row.name].append(row.policy)
    return [
        Table(**row._mapping, policies=policies.get(row.name, {}), loose=loose.get(row.name, ()))
        for row in db.execute(text(_TABLES))
    ]


def _counts(db: Session, tables: Sequence[str]) -> Counts:
    counts: dict[str, dict[Optional[int], int]] = defaultdict(dict)
    for row in db.execute(text(counts_sql(tables))):
        counts[row.name][row.organisation_id] = row.visible
    return counts


def run(owner: Engine) -> Report:
    """`owner`: an engine signed in as the tables' owner, as migrations are."""
    with SystemSession(bind=owner) as db:
        try:
            db.execute(text(READ_ONLY))
            return _run(db)
        finally:
            db.rollback()


def _run(db: Session) -> Report:
    report = Report()
    me = db.execute(text(
        "SELECT rolname::text AS name, rolbypassrls OR rolsuper AS sees_all FROM pg_roles WHERE rolname = current_user"
    )).one()
    if not me.sees_all:
        report.problems.append(f"signed in as {me.name}, which can't count every organisation's rows: "
                               "set MIGRATIONS_DATABASE_URL to the tables' owner")
        return report
    if db.execute(text(f"SELECT 1 FROM pg_roles WHERE rolname = '{rls.APP}'")).scalar() is None:
        report.problems.append(f"the role {rls.APP} doesn't exist: apply the migrations first")
        return report

    tables = _tables(db)
    report.problems += setup_problems(tables, [row.rolname for row in db.execute(text(_BYPASSING))])
    open_to: dict[str, list[str]] = defaultdict(list)
    for row in db.execute(text(_API_ROLES)):
        open_to[row.role].append(row.name)
    report.problems += api_role_problems(open_to)
    policed = [t.name for t in tables if t.secured and t.holds_organisations]
    readable = [t.name for t in tables if t.name in policed and t.readable]
    report.notes.append(f"{len(policed)} tables with policies")
    if closed := sorted({*policed} - {*readable}):
        report.notes.append(f"{rls.APP} can't read at all: {', '.join(closed)}")
    if not readable:
        return report

    expected = _counts(db, readable)
    organisations = db.execute(text("SELECT id FROM public.organisations ORDER BY id")).scalars().all()
    # a policy no row can break is not proved
    if empty := [name for name in readable if not any(owner is not None for owner in expected.get(name, {}))]:
        report.notes.append(f"no rows to check the policy on: {', '.join(empty)}")

    db.execute(text(f"SET LOCAL ROLE {rls.APP}"))
    report.problems += unscoped_problems(_counts(db, readable))
    for organisation_id in organisations:
        with organisation_scope(db, organisation_id):
            report.problems += scoped_problems(organisation_id, _counts(db, readable), expected)
    # and nothing is left over once the last one is done
    report.problems += unscoped_problems(_counts(db, readable))
    report.notes.append(f"read as {rls.APP} for each of {len(organisations)} organisations, and for none")
    return report
