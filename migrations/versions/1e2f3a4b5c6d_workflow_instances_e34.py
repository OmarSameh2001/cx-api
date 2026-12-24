"""workflow_instances: the workflows that run (E3.4, T3.4.1)

Revision ID: 1e2f3a4b5c6d
Revises: 0d1e2f3a4b5c
Create Date: 2026-12-24 12:00:00.000000

One row per response a workflow was started for: where it stands, what its
trigger worked out from the answers, and when its next step is due.

- One instance per workflow and response, whatever the version: a response
  that is submitted and later graded, or an event that is replayed after a
  new version was published, starts nothing more.
- It goes with its response, as it holds answers. The employee and the unit
  it counts for may go without it.
- event_id has no foreign key: handled events are purged.
- An instance is of its organisation's own workflow and of a version of that
  workflow: the foreign keys name both, which takes a unique key more on
  workflows and on workflow_versions. Not so for submissions, where a new
  index would lock a large table: the code and row-level security see to it.
- Row-level security. The API can add and change instances, not delete them.
- The API may delete notifications, of its organisation as for the rest: a
  customer who is erased takes along the messages that quote their answers.

The new keys and foreign keys need a short lock on the tables they are on or
point at: it gives up after half a second of waiting for one, or five seconds
after losing the connection.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from migrations import rls

# revision identifiers, used by Alembic.
revision: str = '1e2f3a4b5c6d'
down_revision: Union[str, Sequence[str], None] = '0d1e2f3a4b5c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

T = 'workflow_instances'


def _limits() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")


def _json(name: str) -> sa.Column:
    return sa.Column(name, postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False)


def _time(name: str, **kw) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), **kw)


def upgrade() -> None:
    _limits()
    op.create_unique_constraint('uq_workflows_id_organisation', 'workflows', ['id', 'organisation_id'])
    op.create_unique_constraint('uq_workflow_versions_id_workflow', 'workflow_versions', ['id', 'workflow_id'])
    op.create_table(
        T,
        sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column('organisation_id', sa.Integer(), sa.ForeignKey('organisations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('workflow_id', sa.Integer(), nullable=False),
        sa.Column('version_id', sa.Integer(), nullable=False),
        sa.Column('submission_id', sa.Integer(), sa.ForeignKey('submissions.id', ondelete='CASCADE'), nullable=True),
        sa.Column('requester_id', sa.Integer(), sa.ForeignKey('employees.id', ondelete='SET NULL'), nullable=True),
        sa.Column('unit_id', sa.Integer(), sa.ForeignKey('units.id', ondelete='SET NULL'), nullable=True),
        sa.Column('event_id', sa.BigInteger(), nullable=True),
        sa.Column('status', sa.String(length=16), server_default='running', nullable=False),
        sa.Column('outcome', sa.String(length=16), nullable=True),
        sa.Column('current_node_id', sa.String(length=40), nullable=False),
        _json('fields'),
        _json('decisions'),
        _json('passes'),
        sa.Column('step_number', sa.Integer(), server_default='0', nullable=False),
        sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
        _time('available_at', server_default=sa.func.now(), nullable=False),
        sa.Column('error', sa.String(length=64), nullable=True),
        sa.Column('error_node_id', sa.String(length=40), nullable=True),
        _time('started_at', server_default=sa.func.now(), nullable=False),
        _time('finished_at', nullable=True),
        _time('updated_at', server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('workflow_id', 'submission_id', name='uq_workflow_instances_workflow_submission'),
        sa.ForeignKeyConstraint(
            ['workflow_id', 'organisation_id'], ['workflows.id', 'workflows.organisation_id'],
            ondelete='CASCADE', name='fk_workflow_instances_workflow',
        ),
        sa.ForeignKeyConstraint(
            ['version_id', 'workflow_id'], ['workflow_versions.id', 'workflow_versions.workflow_id'],
            ondelete='CASCADE', name='fk_workflow_instances_version',
        ),
        sa.CheckConstraint(
            "status IN ('running', 'waiting', 'completed', 'failed')", name='ck_workflow_instances_status',
        ),
    )
    # the queue: running instances by when they're due
    op.create_index(
        'ix_workflow_instances_due', T, ['available_at', 'id'], postgresql_where=sa.text("status = 'running'"),
    )
    op.create_index('ix_workflow_instances_organisation_status', T, ['organisation_id', 'status'])
    # deleting any of these looks its instances up (workflow_id: the unique key)
    for column in ('version_id', 'submission_id', 'requester_id', 'unit_id'):
        op.create_index(f'ix_workflow_instances_{column}', T, [column])
    op.execute(rls.protect("workflow_instances", ("SELECT", "INSERT", "UPDATE")))
    op.execute("GRANT DELETE ON public.notifications TO cx_app")


def downgrade() -> None:
    _limits()
    # its indexes, policy and rights go with it
    op.drop_table(T)
    op.drop_constraint('uq_workflow_versions_id_workflow', 'workflow_versions', type_='unique')
    op.drop_constraint('uq_workflows_id_organisation', 'workflows', type_='unique')
    op.execute("REVOKE DELETE ON public.notifications FROM cx_app")
