"""workflow_tasks: what running workflows ask of people (E3.5, T3.5.3)

Revision ID: 3a4b5c6d7e8f
Revises: 2f3a4b5c6d7e
Create Date: 2026-12-25 00:00:00.000000

- workflow_tasks: one row per person asked, or per role in a unit, with the
  decision and why it was routed there. It goes with its instance, and is of
  the same organisation: the foreign key names both, which takes one unique
  key more on workflow_instances. Employees, roles and units may go without it.
- workflow_instances: `route`, the conditions passed, and `round`, the tasks
  it waits for now. Both have a default or may be empty, so an older API goes
  on working.
- Row-level security. The API can add and change tasks, not delete them.

The new key and foreign keys need a short lock on the tables they are on or
point at: it gives up after half a second of waiting for one, or five seconds
after losing the connection.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from migrations import rls

# revision identifiers, used by Alembic.
revision: str = '3a4b5c6d7e8f'
down_revision: Union[str, Sequence[str], None] = '2f3a4b5c6d7e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

T = 'workflow_tasks'
INSTANCES = 'workflow_instances'


def _limits() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")


def _json(name: str, empty: str) -> sa.Column:
    return sa.Column(
        name, postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text(f"'{empty}'::jsonb"), nullable=False,
    )


def _time(name: str, **kw) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), **kw)


def _link(name: str, table: str) -> sa.Column:
    return sa.Column(name, sa.Integer(), sa.ForeignKey(f'{table}.id', ondelete='SET NULL'), nullable=True)


def upgrade() -> None:
    _limits()
    op.add_column(INSTANCES, _json('route', '[]'))
    op.add_column(INSTANCES, sa.Column('round', sa.Integer(), nullable=True))
    op.create_unique_constraint('uq_workflow_instances_id_organisation', INSTANCES, ['id', 'organisation_id'])
    op.create_table(
        T,
        sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column('organisation_id', sa.Integer(), sa.ForeignKey('organisations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('instance_id', sa.BigInteger(), nullable=False),
        sa.Column('node_id', sa.String(length=40), nullable=False),
        sa.Column('title', sa.String(length=120), server_default='', nullable=False),
        sa.Column('round', sa.Integer(), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(length=16), nullable=False),
        sa.Column('status', sa.String(length=16), server_default='open', nullable=False),
        _link('assignee_id', 'employees'),
        _link('role_id', 'roles'),
        _link('unit_id', 'units'),
        _json('trace', '{}'),
        sa.Column('outcome', sa.String(length=16), nullable=True),
        sa.Column('comment', sa.Text(), nullable=True),
        _link('decided_by', 'employees'),
        _time('decided_at', nullable=True),
        sa.Column('decision_key', sa.String(length=64), nullable=True),
        _time('created_at', server_default=sa.func.now(), nullable=False),
        _time('opened_at', nullable=True),
        _time('claimed_at', nullable=True),
        sa.UniqueConstraint('instance_id', 'round', 'position', name='uq_workflow_tasks_instance_round_position'),
        sa.ForeignKeyConstraint(
            ['instance_id', 'organisation_id'], ['workflow_instances.id', 'workflow_instances.organisation_id'],
            ondelete='CASCADE', name='fk_workflow_tasks_instance',
        ),
        sa.CheckConstraint("kind IN ('approval', 'task', 'revision')", name='ck_workflow_tasks_kind'),
        sa.CheckConstraint("status IN ('pending', 'open', 'done', 'cancelled')", name='ck_workflow_tasks_status'),
        sa.CheckConstraint(
            "outcome IS NULL OR outcome IN ('approved', 'rejected', 'done', 'resubmitted')",
            name='ck_workflow_tasks_outcome',
        ),
    )
    # the inbox, and what deleting an employee, a role or a unit looks up
    op.create_index('ix_workflow_tasks_assignee', T, ['assignee_id', 'status'])
    op.create_index('ix_workflow_tasks_pool', T, ['role_id', 'unit_id', 'status'])
    op.create_index('ix_workflow_tasks_decided_by', T, ['decided_by'])
    op.create_index('ix_workflow_tasks_unit_id', T, ['unit_id'])
    op.create_index('ix_workflow_tasks_organisation_status', T, ['organisation_id', 'status'])
    op.execute(rls.protect("workflow_tasks", ("SELECT", "INSERT", "UPDATE")))


def downgrade() -> None:
    _limits()
    # its indexes, policy and rights go with it
    op.drop_table(T)
    op.drop_constraint('uq_workflow_instances_id_organisation', INSTANCES, type_='unique')
    op.drop_column(INSTANCES, 'round')
    op.drop_column(INSTANCES, 'route')
