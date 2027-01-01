"""workflow_table_rows, workflow_sources (E4.3: T4.3.1, T4.3.3)

Revision ID: 2d3e4f5a6b7c
Revises: 1c2d3e4f5a6b
Create Date: 2027-01-01 00:00:00.000000

- workflow_table_rows: the rows of data tables that a step of a run made,
  changed or found. The foreign keys to the run and the table name the
  organisation too.
- workflow_sources: the responses whose answers are in a column of such a row,
  or in a field that one workflow gave another, so that they can be taken out
  when a response is erased. The response has no foreign key: a cascade would
  take the entry before the erasure has read it.
- Row-level security on both.

Nothing existing changes. An older API can't read a workflow with a table
action, and erases a response without the rows it wrote: deploy the new one
before such a workflow is published. The foreign keys need a short lock on
workflow_instances, data_tables and data_table_rows, which is given up on
after half a second of waiting for it.

The downgrade forgets which rows came from which response: erasing one later
leaves its rows.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from migrations import rls

# revision identifiers, used by Alembic.
revision: str = '2d3e4f5a6b7c'
down_revision: Union[str, Sequence[str], None] = '1c2d3e4f5a6b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ROWS, SOURCES = 'workflow_table_rows', 'workflow_sources'


def _limits() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")


def _in_organisation(table: str, column: str, parent: str, name: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [column, 'organisation_id'], [f'{parent}.id', f'{parent}.organisation_id'],
        ondelete='CASCADE', name=f'fk_{table}_{name}',
    )


def upgrade() -> None:
    _limits()
    op.create_table(
        ROWS,
        sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column('organisation_id', sa.Integer(), nullable=False),
        sa.Column('instance_id', sa.BigInteger(), nullable=False),
        sa.Column('node_id', sa.String(length=40), nullable=False),
        sa.Column('root_id', sa.BigInteger(), nullable=False),
        sa.Column('path', sa.String(length=250), nullable=False),
        sa.Column('table_id', sa.Integer(), nullable=False),
        sa.Column('row_id', sa.Integer(), sa.ForeignKey('data_table_rows.id', ondelete='CASCADE'), nullable=False),
        sa.Column('created', sa.Boolean(), nullable=False),
        sa.Column('step_number', sa.Integer(), nullable=False),
        sa.Column('is_current', sa.Boolean(), nullable=False),
        sa.UniqueConstraint('id', 'organisation_id', name='uq_workflow_table_rows_id_organisation'),
        sa.UniqueConstraint('root_id', 'path', 'row_id', name='uq_workflow_table_rows_step_row'),
        _in_organisation(ROWS, 'instance_id', 'workflow_instances', 'instance'),
        _in_organisation(ROWS, 'table_id', 'data_tables', 'table'),
    )
    op.create_index(
        'uq_workflow_table_rows_created', ROWS, ['root_id', 'path', 'table_id'], unique=True,
        postgresql_where=sa.text('created'),
    )
    for name in ('instance', 'row', 'table'):
        op.create_index(f'ix_workflow_table_rows_{name}', ROWS, [f'{name}_id'])

    op.create_table(
        SOURCES,
        sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column('organisation_id', sa.Integer(), nullable=False),
        sa.Column('table_row_id', sa.BigInteger(), nullable=True),
        sa.Column('instance_id', sa.BigInteger(), nullable=True),
        sa.Column('name', sa.String(length=40), nullable=True),
        sa.Column('submission_id', sa.Integer(), nullable=False),
        sa.CheckConstraint('(table_row_id IS NULL) <> (instance_id IS NULL)', name='ck_workflow_sources_one_place'),
        _in_organisation(SOURCES, 'table_row_id', ROWS, 'table_row'),
        _in_organisation(SOURCES, 'instance_id', 'workflow_instances', 'instance'),
    )
    for name in ('submission', 'table_row', 'instance'):
        op.create_index(f'ix_workflow_sources_{name}', SOURCES, [f'{name}_id'])

    op.execute(rls.protect("workflow_table_rows"))
    op.execute(rls.protect("workflow_sources"))


def downgrade() -> None:
    _limits()
    # their indexes, policies and rights go with them
    op.drop_table(SOURCES)
    op.drop_table(ROWS)
