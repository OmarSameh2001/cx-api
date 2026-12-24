"""data tables and their rows (E3.4, T3.4.5)

Revision ID: 2f3a4b5c6d7e
Revises: 1e2f3a4b5c6d
Create Date: 2026-12-24 00:00:00.000000

- data_tables: an organisation's table definitions.
- data_table_rows: their rows. The foreign key names the organisation too, so
  a row can't be in another one than its table.
- Row-level security on both.
- data_tables read/update/delete join the permission catalogue and are granted
  to every organisation's admin role.

Nothing existing changes. The foreign keys need a short lock on organisations
and employees: it gives up after half a second of waiting for one, or five
seconds after losing the connection.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from migrations import rls

# revision identifiers, used by Alembic.
revision: str = '2f3a4b5c6d7e'
down_revision: Union[str, Sequence[str], None] = '1e2f3a4b5c6d'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACTIONS = ('read', 'update', 'delete')


def _limits() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")


def _timestamps() -> list:
    return [
        sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
        for name in ('created_at', 'updated_at')
    ]


def _employee(name: str) -> sa.Column:
    return sa.Column(name, sa.Integer(), sa.ForeignKey('employees.id', ondelete='SET NULL'), nullable=True)


def upgrade() -> None:
    _limits()
    op.create_table(
        'data_tables',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('organisation_id', sa.Integer(), sa.ForeignKey('organisations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('name', sa.String(length=120), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('definition', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        _employee('created_by'),
        *_timestamps(),
        sa.UniqueConstraint('id', 'organisation_id', name='uq_data_tables_id_organisation'),
    )
    op.create_index(
        'uq_data_tables_organisation_name', 'data_tables', ['organisation_id', sa.text('lower(name)')], unique=True
    )

    op.create_table(
        'data_table_rows',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('organisation_id', sa.Integer(), nullable=False),
        sa.Column('table_id', sa.Integer(), nullable=False),
        sa.Column('data', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        _employee('created_by'),
        _employee('updated_by'),
        *_timestamps(),
        sa.ForeignKeyConstraint(
            ['table_id', 'organisation_id'], ['data_tables.id', 'data_tables.organisation_id'],
            ondelete='CASCADE', name='fk_data_table_rows_table',
        ),
    )
    op.create_index('ix_data_table_rows_table', 'data_table_rows', ['table_id', 'id'])

    op.execute(rls.protect("data_tables"))
    op.execute(rls.protect("data_table_rows"))

    for action in ACTIONS:
        op.execute(
            f"INSERT INTO permissions (resource, action) SELECT 'data_tables', '{action}' "
            f"WHERE NOT EXISTS (SELECT 1 FROM permissions WHERE resource = 'data_tables' AND action = '{action}')"
        )
    op.execute(
        "INSERT INTO role_permissions (role_id, permission_id, updated_at) "
        "SELECT r.id, p.id, now() FROM roles r "
        "JOIN permissions p ON p.resource = 'data_tables' "
        "WHERE r.is_system AND NOT EXISTS ("
        "  SELECT 1 FROM role_permissions rp WHERE rp.role_id = r.id AND rp.permission_id = p.id)"
    )


def downgrade() -> None:
    _limits()
    op.execute(
        "DELETE FROM role_permissions WHERE permission_id IN "
        "(SELECT id FROM permissions WHERE resource = 'data_tables')"
    )
    op.execute("DELETE FROM permissions WHERE resource = 'data_tables'")
    # their indexes, policies and rights go with them
    op.drop_table('data_table_rows')
    op.drop_table('data_tables')
