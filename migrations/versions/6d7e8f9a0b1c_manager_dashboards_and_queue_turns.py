"""dashboards:read for existing manager roles, and indexes for the queues' turns

Revision ID: 6d7e8f9a0b1c
Revises: 5c6d7e8f9a0b
Create Date: 2026-12-27 12:00:00.000000

- An organisation made since E3.8 starts with a manager role that may read
  dashboards. This gives it to that role in the older ones: the role named
  "manager" that isn't the admin role and still has submissions:read. Any
  other role, a renamed one too, is the organisation's own and stays as it is.
  Running it again changes nothing.
- event_outbox and notification_deliveries: an index of what waits, by
  organisation, as the organisations take turns (common/turns.py). The jobs
  work without them, only slower.

A role that already had the permission keeps its own row. The rows added here
have no `updated_by` and an `updated_at` of their own, so the downgrade takes
away these and no others. A role that somebody has saved since has new rows,
and keeps the permission.

Building an index stops writes to its table meanwhile. Waiting for a lock is
given up on after half a second.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '6d7e8f9a0b1c'
down_revision: Union[str, Sequence[str], None] = '5c6d7e8f9a0b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# marks the rows this migration adds
GIVEN_AT = "TIMESTAMPTZ '2026-12-27 12:00:00+00'"


def _limits() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")


def upgrade() -> None:
    _limits()
    op.execute(
        "INSERT INTO role_permissions (role_id, permission_id, updated_at) "
        f"SELECT r.id, p.id, {GIVEN_AT} FROM roles r "
        "JOIN permissions p ON p.resource = 'dashboards' AND p.action = 'read' "
        "WHERE r.name = 'manager' AND NOT r.is_system "
        "AND EXISTS ("
        "  SELECT 1 FROM role_permissions rp JOIN permissions held ON held.id = rp.permission_id "
        "  WHERE rp.role_id = r.id AND held.resource = 'submissions' AND held.action = 'read') "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM role_permissions rp WHERE rp.role_id = r.id AND rp.permission_id = p.id)"
    )
    op.create_index(
        'ix_event_outbox_turns', 'event_outbox', ['organisation_id', 'available_at', 'id'],
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        'ix_notification_deliveries_turns', 'notification_deliveries', ['organisation_id', 'next_attempt_at', 'id'],
        postgresql_where=sa.text("status IN ('pending', 'sending')"),
    )


def downgrade() -> None:
    _limits()
    op.drop_index('ix_notification_deliveries_turns', table_name='notification_deliveries')
    op.drop_index('ix_event_outbox_turns', table_name='event_outbox')
    op.execute(
        f"DELETE FROM role_permissions WHERE updated_by IS NULL AND updated_at = {GIVEN_AT} "
        "AND permission_id IN (SELECT id FROM permissions WHERE resource = 'dashboards' AND action = 'read')"
    )
