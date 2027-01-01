"""workflows: runs that are cancelled, wait or start another; form steps (E4.1)

Revision ID: 8f9a0b1c2d3e
Revises: 7e8f9a0b1c2d
Create Date: 2026-12-31 00:00:00.000000

- workflow_instances: the status `cancelled`; `wake_at`, when a waiting one
  goes on by itself, with an index for the engine's queue; and for one that
  another started, `parent_id`, `parent_step` and `depth`. It goes with its
  parent and is of the same organisation. A step run twice starts one: the
  unique key on both.
- One instance per workflow and response now holds only for those an event
  started, as a workflow may run another one several times for one response.
- workflow_tasks: the kind `form`, and `answer_submission_id`, the response
  its person is writing or sent.

DEPLOY THE API WITH THIS. An older one starts a workflow with ON CONFLICT
(workflow_id, submission_id), which the partial index no longer matches: it
starts none until the new API runs. Its events are kept and tried again.

The downgrade can't keep what the older API doesn't know. It deletes the runs
that another one started and the tasks to fill in a form, and marks as failed
what was cancelled or waits for any of these or for a time.

The checks and keys need a short lock on their tables, which is given up on
after half a second of waiting for it.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '8f9a0b1c2d3e'
down_revision: Union[str, Sequence[str], None] = '7e8f9a0b1c2d'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INSTANCES = 'workflow_instances'
TASKS = 'workflow_tasks'
ONE_EACH = 'uq_workflow_instances_workflow_submission'
STATUSES = "'running', 'waiting', 'completed', 'failed'"
KINDS = "'approval', 'task', 'revision'"


def _limits() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")


def _check(table: str, name: str, condition: str) -> None:
    op.drop_constraint(name, table, type_='check')
    op.create_check_constraint(name, table, condition)


def upgrade() -> None:
    _limits()
    _check(INSTANCES, 'ck_workflow_instances_status', f"status IN ({STATUSES}, 'cancelled')")
    op.add_column(INSTANCES, sa.Column('wake_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column(INSTANCES, sa.Column('parent_id', sa.BigInteger(), nullable=True))
    op.add_column(INSTANCES, sa.Column('parent_step', sa.Integer(), nullable=True))
    op.add_column(INSTANCES, sa.Column('depth', sa.Integer(), server_default='0', nullable=False))
    op.create_foreign_key(
        'fk_workflow_instances_parent', INSTANCES, INSTANCES, ['parent_id', 'organisation_id'],
        ['id', 'organisation_id'], ondelete='CASCADE',
    )
    op.create_unique_constraint('uq_workflow_instances_parent_step', INSTANCES, ['parent_id', 'parent_step'])
    op.create_index(
        'ix_workflow_instances_wake', INSTANCES, ['wake_at', 'id'],
        postgresql_where=sa.text("status = 'waiting' AND wake_at IS NOT NULL"),
    )
    op.drop_constraint(ONE_EACH, INSTANCES, type_='unique')
    op.create_index(
        ONE_EACH, INSTANCES, ['workflow_id', 'submission_id'], unique=True,
        postgresql_where=sa.text('parent_id IS NULL'),
    )

    _check(TASKS, 'ck_workflow_tasks_kind', f"kind IN ({KINDS}, 'form')")
    op.add_column(TASKS, sa.Column('answer_submission_id', sa.Integer(), nullable=True))
    op.create_foreign_key(
        'fk_workflow_tasks_answer_submission', TASKS, 'submissions', ['answer_submission_id'], ['id'],
        ondelete='SET NULL',
    )
    op.create_index('ix_workflow_tasks_answer_submission_id', TASKS, ['answer_submission_id'])


def downgrade() -> None:
    _limits()
    # without a round, a waiting one waits for another run, a time or an event
    op.execute(
        "UPDATE workflow_instances i SET status = 'failed', error = 'node_not_supported', "
        "error_node_id = current_node_id, finished_at = now() "
        "WHERE i.status = 'waiting' AND (i.round IS NULL OR EXISTS (SELECT 1 FROM workflow_tasks t "
        "WHERE t.instance_id = i.id AND t.round = i.round AND t.kind = 'form'))"
    )
    op.execute(
        "UPDATE workflow_instances SET status = 'failed', error = coalesce(error, 'cancelled'), "
        "error_node_id = coalesce(error_node_id, current_node_id) WHERE status = 'cancelled'"
    )
    op.execute("DELETE FROM workflow_instances WHERE parent_id IS NOT NULL")
    op.execute("DELETE FROM workflow_tasks WHERE kind = 'form'")

    op.drop_index('ix_workflow_tasks_answer_submission_id', table_name=TASKS)
    op.drop_constraint('fk_workflow_tasks_answer_submission', TASKS, type_='foreignkey')
    op.drop_column(TASKS, 'answer_submission_id')
    _check(TASKS, 'ck_workflow_tasks_kind', f"kind IN ({KINDS})")

    op.drop_index(ONE_EACH, table_name=INSTANCES)
    op.create_unique_constraint(ONE_EACH, INSTANCES, ['workflow_id', 'submission_id'])
    op.drop_index('ix_workflow_instances_wake', table_name=INSTANCES)
    op.drop_constraint('uq_workflow_instances_parent_step', INSTANCES, type_='unique')
    op.drop_constraint('fk_workflow_instances_parent', INSTANCES, type_='foreignkey')
    for name in ('depth', 'parent_step', 'parent_id', 'wake_at'):
        op.drop_column(INSTANCES, name)
    _check(INSTANCES, 'ck_workflow_instances_status', f"status IN ({STATUSES})")
