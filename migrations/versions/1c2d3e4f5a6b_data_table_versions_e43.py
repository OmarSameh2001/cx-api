"""data_table_versions (E4.3: T4.3.5)

Revision ID: 1c2d3e4f5a6b
Revises: 0b1c2d3e4f5a
Create Date: 2027-01-01 00:00:00.000000

- data_table_versions: what each data table's definition was, one row for each
  change. The foreign key names the organisation too, so a version can't be in
  another one than its table. Row-level security; the API may add and read
  them, never change one.
- Every table there is gets its definition of now as version 1. Who wrote that
  one isn't known (it may have been changed since the table was made), so it
  names nobody.

An older API goes on working but adds no versions: deploy the new one soon
after. The foreign keys need a short lock on data_tables and employees, which
is given up on after half a second of waiting for it.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from migrations import rls

# revision identifiers, used by Alembic.
revision: str = '1c2d3e4f5a6b'
down_revision: Union[str, Sequence[str], None] = '0b1c2d3e4f5a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _limits() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")


def upgrade() -> None:
    _limits()
    op.create_table(
        'data_table_versions',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('organisation_id', sa.Integer(), nullable=False),
        sa.Column('table_id', sa.Integer(), nullable=False),
        sa.Column('number', sa.Integer(), nullable=False),
        sa.Column('definition', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('changed_by', sa.Integer(), sa.ForeignKey('employees.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ['table_id', 'organisation_id'], ['data_tables.id', 'data_tables.organisation_id'],
            ondelete='CASCADE', name='fk_data_table_versions_table',
        ),
        sa.UniqueConstraint('table_id', 'number', name='uq_data_table_versions_table_number'),
    )
    op.execute(
        "INSERT INTO data_table_versions (organisation_id, table_id, number, definition, created_at) "
        "SELECT organisation_id, id, 1, definition, updated_at FROM data_tables ORDER BY id"
    )
    op.execute(rls.protect("data_table_versions", ("SELECT", "INSERT")))


def downgrade() -> None:
    _limits()
    # its index, policy and rights go with it
    op.drop_table('data_table_versions')
