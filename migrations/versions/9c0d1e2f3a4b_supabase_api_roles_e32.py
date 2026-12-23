"""no rights for Supabase's own API roles (E3.2)

Revision ID: 9c0d1e2f3a4b
Revises: 8b9c0d1e2f3a
Create Date: 2026-12-23 14:00:00.000000

Supabase puts an API of its own in front of the public schema. It works as
`anon` for anyone holding the project's public key, and as `authenticated`,
and Supabase gives both every right on every table there. Row-level security
closes the tables that have it, but not the others, and TRUNCATE isn't held
back by it. This app never uses that API, so the two get nothing.

- Tables, sequences and functions there now, and those postgres makes later.
- Functions are taken from PUBLIC as well: Postgres lets everyone run a new
  one. The ones here are triggers, which fire without that right. A later
  migration that adds a function has to do the same for it.
- `service_role`, and the storage and auth schemas, stay as they are:
  Supabase's file storage works through them.

Does nothing where the two roles don't exist (any Postgres but Supabase's).
"""
from typing import Sequence, Union

from alembic import op

revision: str = '9c0d1e2f3a4b'
down_revision: Union[str, Sequence[str], None] = '8b9c0d1e2f3a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def for_each_api_role(*statements: str) -> str:
    """Runs each statement, with the role's name added at its end."""
    lines = "\n    ".join(f"EXECUTE '{sql} ' || api_role;" for sql in statements)
    return f"""
DO $$
DECLARE api_role text;
BEGIN
  FOR api_role IN SELECT quote_ident(rolname) FROM pg_roles WHERE rolname IN ('anon', 'authenticated') LOOP
    {lines}
  END LOOP;
END $$"""


def upgrade() -> None:
    op.execute(";\n".join([
        "SET LOCAL lock_timeout = '500ms'",
        "SET LOCAL idle_in_transaction_session_timeout = '5s'",
        for_each_api_role(
            "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM",
            "REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM",
            "REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC,",
            # for what the role running this (postgres) makes from now on
            "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM",
            "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM",
            "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON FUNCTIONS FROM",
        ),
    ]))


def downgrade() -> None:
    # what Supabase had given them in the project this was written for. A newer
    # project may have started with less
    op.execute(";\n".join([
        "SET LOCAL lock_timeout = '500ms'",
        "SET LOCAL idle_in_transaction_session_timeout = '5s'",
        for_each_api_role(
            "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO",
            "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO",
            "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON FUNCTIONS TO",
            "GRANT ALL ON ALL TABLES IN SCHEMA public TO",
            "GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO",
            "GRANT ALL ON ALL FUNCTIONS IN SCHEMA public TO PUBLIC,",
        ),
    ]))
