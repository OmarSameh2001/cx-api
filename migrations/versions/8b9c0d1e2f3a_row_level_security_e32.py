"""row-level security: roles, rights and policies (E3.2, T3.2.1 and T3.2.3)

Revision ID: 8b9c0d1e2f3a
Revises: 7a8b9c0d1e2f
Create Date: 2026-12-23 12:30:00.000000

- cx_app: the role the API signs in with. It sees the rows of one
  organisation at a time (migrations/rls.py) and can do only what the API's
  code does.
- cx_system: sees every organisation, for the code that has to (sign-in,
  background jobs, platform admins). It can read and write rows, and owns
  nothing.
- Neither can sign in yet, and neither has a password here, because this file
  is in git: `python scripts.py db:roles` sets them.

An API that still connects as postgres isn't affected: it owns the tables, so
the policies don't apply to it.

The policies need an exclusive lock on every table they protect, held until
the commit. It is all sent in one go to keep that short, and gives up after
half a second of waiting for a table, or five seconds after losing the
connection (see the migration before this one).
"""
from typing import Sequence, Union

from alembic import op

from migrations import rls

revision: str = '8b9c0d1e2f3a'
down_revision: Union[str, Sequence[str], None] = '7a8b9c0d1e2f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ROLES = """
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'cx_app') THEN
    CREATE ROLE cx_app NOLOGIN NOBYPASSRLS;
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'cx_system') THEN
    CREATE ROLE cx_system NOLOGIN BYPASSRLS;
  END IF;
END $$;
-- lets `scripts.py db:rls-check` read as cx_app; it gives postgres no new rights
GRANT cx_app TO CURRENT_USER WITH INHERIT FALSE, SET TRUE;
GRANT USAGE ON SCHEMA public TO cx_app, cx_system"""

READ = ("SELECT",)
READ_WRITE = ("SELECT", "INSERT", "UPDATE")
# an audit trail the API can't rewrite, and an outbox only the relay updates
APPEND = ("SELECT", "INSERT")

# in the order the upgrade protects them
PROTECTED = (
    "organisations", "units", "employees", "roles", "role_permissions", "assignments", "customers",
    "forms", "form_fields", "form_versions", "submissions", "submission_values",
    "form_customer_assignments", "files", "file_limits", "lookup_lists", "kiosks", "custom_domains",
    "connections", "connector_links", "notifications", "notification_deliveries", "user_identities",
    "audit_events", "event_outbox", "tenants",
)


def upgrade() -> None:
    op.execute(";\n".join([
        "SET LOCAL lock_timeout = '500ms'",
        "SET LOCAL idle_in_transaction_session_timeout = '5s'",
        ROLES,

        # its own row only: branding, logo, retention and Slack settings
        rls.protect("organisations", ("SELECT", "UPDATE")),
        rls.protect("units"),
        rls.protect("employees"),
        rls.protect("roles"),
        rls.protect("role_permissions", ("SELECT", "INSERT", "DELETE")),
        rls.protect("assignments"),
        rls.protect("customers"),

        rls.protect("forms"),
        rls.protect("form_fields"),
        # deleted with their form, by its foreign key
        rls.protect("form_versions", READ_WRITE),
        rls.protect("submissions"),
        rls.protect("submission_values"),
        rls.protect("form_customer_assignments"),
        rls.protect("files"),
        rls.protect("file_limits"),
        # the platform's defaults, which belong to no organisation
        f"CREATE POLICY cx_platform_default ON public.file_limits FOR SELECT TO cx_app "
        f"USING (file_limits.organisation_id IS NULL AND {rls.CURRENT} IS NOT NULL)",
        rls.protect("lookup_lists"),
        rls.protect("kiosks"),
        rls.protect("custom_domains"),
        rls.protect("connections"),
        # queued by the event relay; the API retries them
        rls.protect("connector_links", ("SELECT", "UPDATE")),

        rls.protect("notifications", READ_WRITE),
        rls.protect("notification_deliveries"),
        # added by the sign-in callback; an employee can list and unlink theirs
        rls.protect("user_identities", ("SELECT", "DELETE")),
        rls.protect("audit_events", APPEND),
        rls.protect("event_outbox", APPEND),
        # only platform admins read it
        rls.protect("tenants", ()),

        # the same for every organisation
        rls.grant("permissions", READ),
        rls.grant("subscription_plans", READ),
        # the relay's and the jobs' own
        rls.grant("processed_events", ()),
        rls.grant("failed_jobs", ()),
        # no route uses these any more
        rls.grant("tenant_platform_configs", ()),
        rls.grant("keywords", ()),
        rls.grant("mentions", ()),
        rls.grant("mention_keywords", ()),
        rls.grant("mention_notification_rules", ()),
        rls.grant("mention_notification_deliveries", ()),
    ]))


def downgrade() -> None:
    # Only once nothing signs in as these roles. Dropping them fails, and
    # undoes the rest, if a later migration gave them rights it didn't take back.
    op.execute(";\n".join([
        "SET LOCAL lock_timeout = '500ms'",
        "SET LOCAL idle_in_transaction_session_timeout = '5s'",
        "DROP POLICY cx_platform_default ON public.file_limits",
        *(rls.unprotect(table) for table in PROTECTED),
        "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM cx_app, cx_system",
        "REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM cx_app, cx_system",
        "REVOKE ALL ON SCHEMA public FROM cx_app, cx_system",
        "DROP ROLE cx_app",
        "DROP ROLE cx_system",
    ]))
