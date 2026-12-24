"""Row-level security for one table (M3, E3.2), as SQL for migrations.

A policy shows the `cx_app` role only the rows of the organisation in the
Postgres setting `cx.organisation_id` (common/db_scope.py writes it). With
none set it shows nothing. `cx_system` and the tables' owner aren't limited.

A migration that adds a table calls one of these after creating it:

    op.execute(rls.protect("workflows"))                  # an organisation's rows
    op.execute(rls.grant("currencies", app=("SELECT",)))  # the same for everyone

`cx_app` has no rights on a table until then, so one that is forgotten fails
loudly instead of showing every organisation's rows (tests/test_rls.py fails
first).

Applied migrations call these too: what they return for the same arguments
must not change.
"""

from typing import Sequence

APP = "cx_app"
SYSTEM = "cx_system"
POLICY = "cx_organisation"
ALL = ("SELECT", "INSERT", "UPDATE", "DELETE")

# In a subselect, so Postgres reads the setting once per query and not once
# per row. An unset setting is null, or '' after a transaction that had one.
CURRENT = "(SELECT nullif(current_setting('cx.organisation_id', true), '')::int)"

# tables that reach their organisation through a parent: column, parent
PARENTS = {
    "assignments": ("unit_id", "units"),
    "form_fields": ("form_id", "forms"),
    "form_versions": ("form_id", "forms"),
    "role_permissions": ("role_id", "roles"),
    "workflow_versions": ("workflow_id", "workflows"),
}
# what cx_app may read without a policy: the same for every organisation
SHARED = {"permissions", "subscription_plans"}


def owner_of(table: str) -> str:
    """The organisation a row of this table belongs to."""
    if table == "organisations":
        return "organisations.id"
    if table in PARENTS:
        column, parent = PARENTS[table]
        return (f"(SELECT {parent}.organisation_id FROM public.{parent} "
                f"WHERE {parent}.id = {table}.{column})")
    return f"{table}.organisation_id"


def protect(table: str, app: Sequence[str] = ALL) -> str:
    """Rows of one organisation only, for reads and writes, and the rights the
    API needs on the table (`app`)."""
    own = f"{owner_of(table)} = {CURRENT}"
    return ";\n".join([
        f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY",
        # named, never PUBLIC: Supabase's anon and authenticated roles hold
        # rights on every table, and a policy for PUBLIC would let them in
        f"CREATE POLICY {POLICY} ON public.{table} TO {APP} USING ({own}) WITH CHECK ({own})",
        grant(table, app),
    ])


def grant(table: str, app: Sequence[str] = ALL) -> str:
    """Rights without a policy: only for a table that holds nothing of any
    organisation, or that `cx_app` doesn't touch (app=())."""
    parts = [f"GRANT {', '.join(ALL)} ON public.{table} TO {SYSTEM}"]
    if app:
        parts.append(f"GRANT {', '.join(app)} ON public.{table} TO {APP}")
    # inserting takes the next id from the table's own sequence
    inserts = f"{APP}, {SYSTEM}" if "INSERT" in app else SYSTEM
    parts.append(f"""DO $$
DECLARE own_sequence regclass;
BEGIN
  FOR own_sequence IN
    SELECT s.oid FROM pg_class s JOIN pg_depend d ON d.objid = s.oid
    WHERE s.relkind = 'S' AND d.classid = 'pg_class'::regclass
      AND d.refclassid = 'pg_class'::regclass AND d.refobjid = 'public.{table}'::regclass
  LOOP
    EXECUTE 'GRANT USAGE ON SEQUENCE ' || own_sequence::text || ' TO {inserts}';
  END LOOP;
END $$""")
    return ";\n".join(parts)


def unprotect(table: str) -> str:
    """Undoes the policy, for a downgrade that keeps the table."""
    return ";\n".join([
        f"DROP POLICY {POLICY} ON public.{table}",
        f"ALTER TABLE public.{table} DISABLE ROW LEVEL SECURITY",
    ])
