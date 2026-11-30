"""distribution and results (E2.6, E2.7)

Revision ID: b3c4d5e6f7a8
Revises: a2b3c4d5e6f7
Create Date: 2026-11-30 00:00:00.000000

- form_customer_assignments gets its email invitation (T2.6.2): email_status
  (queued, sent, failed; null when never emailed), email_queued_at,
  email_sent_at, email_count, the last delivery (email_delivery_id, cleared
  when finished deliveries are purged), and opened_at: the first time the
  customer opened their personal link.
- form_fields.tags: a question's labels for reading results (T2.7.3); null
  means none. Published versions hold them in their snapshot, and versions
  from before this read as having none, so no data is rewritten.

Every column is nullable or has a default, so nothing existing changes.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'b3c4d5e6f7a8'
down_revision: Union[str, Sequence[str], None] = 'a2b3c4d5e6f7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

T = 'form_customer_assignments'


def upgrade() -> None:
    op.add_column(T, sa.Column('email_status', sa.String(length=16), nullable=True))
    op.add_column(T, sa.Column('email_queued_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column(T, sa.Column('email_sent_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column(T, sa.Column('email_count', sa.SmallInteger(), server_default='0', nullable=False))
    op.add_column(T, sa.Column('email_delivery_id', sa.BigInteger(), nullable=True))
    op.add_column(T, sa.Column('opened_at', sa.DateTime(timezone=True), nullable=True))
    op.create_foreign_key(
        'form_customer_assignments_email_delivery_id_fkey', T, 'notification_deliveries',
        ['email_delivery_id'], ['id'], ondelete='SET NULL',
    )
    op.create_check_constraint(
        'ck_form_customer_assignments_email_status', T, "email_status IN ('queued', 'sent', 'failed')",
    )
    # a send's result finds its assignment, and the purge of deliveries clears it
    op.create_index(
        'ix_form_customer_assignments_email_delivery_id', T, ['email_delivery_id'],
        postgresql_where=sa.text('email_delivery_id IS NOT NULL'),
    )

    op.add_column('form_fields', sa.Column('tags', postgresql.JSONB(astext_type=sa.Text()), nullable=True))


def downgrade() -> None:
    op.drop_column('form_fields', 'tags')

    op.drop_index('ix_form_customer_assignments_email_delivery_id', table_name=T)
    op.drop_constraint('ck_form_customer_assignments_email_status', T, type_='check')
    op.drop_constraint('form_customer_assignments_email_delivery_id_fkey', T, type_='foreignkey')
    op.drop_column(T, 'opened_at')
    op.drop_column(T, 'email_delivery_id')
    op.drop_column(T, 'email_count')
    op.drop_column(T, 'email_sent_at')
    op.drop_column(T, 'email_queued_at')
    op.drop_column(T, 'email_status')
