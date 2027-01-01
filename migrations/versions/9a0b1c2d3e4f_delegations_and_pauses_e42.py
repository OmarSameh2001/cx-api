"""task_delegations, delegated tasks, paused deadlines (E4.2: T4.2.1, T4.2.2)

Revision ID: 9a0b1c2d3e4f
Revises: 8f9a0b1c2d3e
Create Date: 2027-01-01 00:00:00.000000

- task_delegations: who gets whose workflow tasks, and when. Row-level security.
- workflow_tasks: `delegated_from_id` and `delegation_id`, while somebody has
  a task for somebody else, and `paused_at`, since when its deadline stands
  still. All empty on the tasks there are.

Every new column may be empty, so an older API goes on working with them. But
an older deadline job doesn't know a paused task or a delegation that is over:
deploy the API before anybody uses either. The foreign keys need a short lock
on their tables, which is given up on after half a second of waiting for it.

The downgrade gives the open tasks back to those they were for, but for a form
that the delegate has sent, which the next run of the relay closes. Paused
tasks lose their pause: the older deadline job goes by the time they had, so
one whose deadline has passed meanwhile escalates at once.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from migrations import rls

# revision identifiers, used by Alembic.
revision: str = '9a0b1c2d3e4f'
down_revision: Union[str, Sequence[str], None] = '8f9a0b1c2d3e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TASKS = 'workflow_tasks'


def _limits() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")


def _time(name: str, **more) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), **more)


def upgrade() -> None:
    _limits()
    op.create_table(
        'task_delegations',
        sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column('organisation_id', sa.Integer(), sa.ForeignKey('organisations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('employee_id', sa.Integer(), sa.ForeignKey('employees.id', ondelete='CASCADE'), nullable=False),
        sa.Column('delegate_id', sa.Integer(), sa.ForeignKey('employees.id', ondelete='CASCADE'), nullable=False),
        _time('starts_at', nullable=False),
        _time('ends_at', nullable=False),
        _time('ended_at', nullable=True),
        sa.Column('workflow_ids', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('employees.id', ondelete='SET NULL'), nullable=True),
        _time('created_at', server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint('employee_id <> delegate_id', name='ck_task_delegations_two_people'),
        sa.CheckConstraint('starts_at < ends_at', name='ck_task_delegations_times'),
    )
    op.create_index(
        'ix_task_delegations_organisation_employee', 'task_delegations', ['organisation_id', 'employee_id', 'ends_at']
    )
    op.create_index('ix_task_delegations_employee', 'task_delegations', ['employee_id'])
    op.create_index('ix_task_delegations_delegate', 'task_delegations', ['delegate_id'])
    op.execute(rls.protect("task_delegations", ("SELECT", "INSERT", "UPDATE")))

    op.add_column(TASKS, sa.Column('delegated_from_id', sa.Integer(), nullable=True))
    op.add_column(TASKS, sa.Column('delegation_id', sa.BigInteger(), nullable=True))
    op.add_column(TASKS, _time('paused_at', nullable=True))
    op.create_foreign_key(
        'fk_workflow_tasks_delegated_from', TASKS, 'employees', ['delegated_from_id'], ['id'], ondelete='SET NULL'
    )
    op.create_foreign_key(
        'fk_workflow_tasks_delegation', TASKS, 'task_delegations', ['delegation_id'], ['id'], ondelete='SET NULL'
    )
    op.create_index(
        'ix_workflow_tasks_delegated_open', TASKS, ['delegation_id', 'id'],
        postgresql_where=sa.text("status = 'open' AND delegated_from_id IS NOT NULL"),
    )
    op.create_index(
        'ix_workflow_tasks_delegation', TASKS, ['delegation_id'],
        postgresql_where=sa.text('delegation_id IS NOT NULL'),
    )
    op.create_index(
        'ix_workflow_tasks_delegated_from', TASKS, ['delegated_from_id'],
        postgresql_where=sa.text('delegated_from_id IS NOT NULL'),
    )


def downgrade() -> None:
    _limits()
    op.execute(
        "UPDATE workflow_tasks SET assignee_id = delegated_from_id, answer_submission_id = NULL "
        "WHERE status = 'open' AND delegated_from_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM submissions s "
        "WHERE s.id = workflow_tasks.answer_submission_id AND s.status IN ('submitted', 'late'))"
    )
    for name in ('delegated_from', 'delegation', 'delegated_open'):
        op.drop_index(f'ix_workflow_tasks_{name}', table_name=TASKS)
    op.drop_constraint('fk_workflow_tasks_delegation', TASKS, type_='foreignkey')
    op.drop_constraint('fk_workflow_tasks_delegated_from', TASKS, type_='foreignkey')
    for name in ('paused_at', 'delegation_id', 'delegated_from_id'):
        op.drop_column(TASKS, name)
    # its indexes, policy and rights go with it
    op.drop_table('task_delegations')
