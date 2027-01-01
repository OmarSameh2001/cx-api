"""hash chain on workflow histories, and the audit log's grants (E4.4)

The chain columns are nullable: entries from before stay unchained.

cx_app could only read and add audit entries already; that is said again here,
whatever has been granted since. cx_system, which the retention purge runs on,
loses UPDATE and TRUNCATE. The append-only trigger stays.

Revision ID: 3e4f5a6b7c8d
Revises: 2d3e4f5a6b7c
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "3e4f5a6b7c8d"
down_revision: Union[str, Sequence[str], None] = "2d3e4f5a6b7c"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.add_column("audit_events", sa.Column("chain_seq", sa.Integer()))
    op.add_column("audit_events", sa.Column("prev_hash", sa.String(64)))
    op.add_column("audit_events", sa.Column("hash", sa.String(64)))
    op.add_column("workflow_instances", sa.Column("chain_seq", sa.Integer()))
    op.add_column("workflow_instances", sa.Column("chain_hash", sa.String(64)))
    op.add_column("workflow_instances", sa.Column("chain_checked_at", sa.DateTime(timezone=True)))
    op.create_index(
        "ix_workflow_instances_chain_checked", "workflow_instances", ["chain_checked_at", "id"],
        postgresql_where=sa.text("chain_seq IS NOT NULL"),
    )
    op.execute("REVOKE UPDATE, DELETE, TRUNCATE ON public.audit_events FROM cx_app")
    op.execute("REVOKE UPDATE, TRUNCATE ON public.audit_events FROM cx_system")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("GRANT UPDATE ON public.audit_events TO cx_system")
    op.drop_index("ix_workflow_instances_chain_checked", "workflow_instances")
    for column in ("chain_checked_at", "chain_hash", "chain_seq"):
        op.drop_column("workflow_instances", column)
    for column in ("hash", "prev_hash", "chain_seq"):
        op.drop_column("audit_events", column)
