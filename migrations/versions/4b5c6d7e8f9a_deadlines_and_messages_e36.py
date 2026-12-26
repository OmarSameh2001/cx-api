"""business_calendars, task deadlines, Teams webhook (E3.6: T3.6.1, T3.6.3, T3.6.7)

Revision ID: 4b5c6d7e8f9a
Revises: 3a4b5c6d7e8f
Create Date: 2026-12-25 12:00:00.000000

- business_calendars: when an organisation works. One row per organisation;
  one without a row has the defaults (modules/calendars). Row-level security.
- workflow_tasks: `due_at`, and what the deadline job keeps: `timer_at` (when
  it must look at the task next), `reminded_at` and `overdue_at`. All empty on
  the tasks there are: those have no deadline. The index is the job's queue.
- organisations: the Teams webhook, encrypted like Slack's, and its hint.

Every new column may be empty, so an older API goes on working with them. But
it can't read a workflow that is saved or published by the new one, whose
document has the new settings: deploy the API before anybody does. The short
lock each table needs is given up on after half a second.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from migrations import rls

# revision identifiers, used by Alembic.
revision: str = '4b5c6d7e8f9a'
down_revision: Union[str, Sequence[str], None] = '3a4b5c6d7e8f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TASKS = 'workflow_tasks'
TIMES = ('due_at', 'timer_at', 'reminded_at', 'overdue_at')


def _limits() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")


def upgrade() -> None:
    _limits()
    json = postgresql.JSONB(astext_type=sa.Text())
    op.create_table(
        'business_calendars',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('organisation_id', sa.Integer(), sa.ForeignKey('organisations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('timezone', sa.String(length=64), nullable=False),
        sa.Column('weekend_days', json, nullable=False),
        sa.Column('work_start', sa.Time(), nullable=False),
        sa.Column('work_end', sa.Time(), nullable=False),
        sa.Column('holidays', json, nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('organisation_id', name='uq_business_calendars_organisation'),
        sa.CheckConstraint('work_start < work_end', name='ck_business_calendars_hours'),
    )
    op.execute(rls.protect("business_calendars", ("SELECT", "INSERT", "UPDATE")))

    for name in TIMES:
        op.add_column(TASKS, sa.Column(name, sa.DateTime(timezone=True), nullable=True))
    op.create_index(
        'ix_workflow_tasks_timer', TASKS, ['timer_at', 'id'],
        postgresql_where=sa.text("status = 'open' AND timer_at IS NOT NULL"),
    )

    op.add_column('organisations', sa.Column('teams_webhook_encrypted', sa.Text(), nullable=True))
    op.add_column('organisations', sa.Column('teams_webhook_hint', sa.String(length=8), nullable=True))


def downgrade() -> None:
    _limits()
    op.drop_column('organisations', 'teams_webhook_hint')
    op.drop_column('organisations', 'teams_webhook_encrypted')
    op.drop_index('ix_workflow_tasks_timer', table_name=TASKS)
    for name in reversed(TIMES):
        op.drop_column(TASKS, name)
    # its policy and rights go with it
    op.drop_table('business_calendars')
