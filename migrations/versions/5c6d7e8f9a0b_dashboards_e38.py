"""data_sources, dashboards and saved_queries (E3.8: T3.8.1, T3.8.7, T3.8.8)

Revision ID: 5c6d7e8f9a0b
Revises: 4b5c6d7e8f9a
Create Date: 2026-12-26 12:00:00.000000

- data_sources: what a form's charts were built on, one row per form.
- dashboards: pages of charts; the widgets are inside `definition`.
- saved_queries: charts kept to start others from.
- Row-level security on all three.
- dashboards read/update/delete join the permission catalogue and are granted
  to every organisation's admin role.

Nothing existing changes. The foreign keys need a short lock on organisations,
employees and forms: it gives up after half a second of waiting for one, or
five seconds after losing the connection.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from migrations import rls

# revision identifiers, used by Alembic.
revision: str = '5c6d7e8f9a0b'
down_revision: Union[str, Sequence[str], None] = '4b5c6d7e8f9a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACTIONS = ('read', 'update', 'delete')


def _limits() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")


def _id() -> sa.Column:
    return sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True)


def _of(name: str, target: str) -> sa.Column:
    """A row that goes when what it belongs to does."""
    return sa.Column(name, sa.Integer(), sa.ForeignKey(target, ondelete='CASCADE'), nullable=False)


def _json(name: str) -> sa.Column:
    return sa.Column(name, postgresql.JSONB(astext_type=sa.Text()), nullable=False)


def _created_by() -> sa.Column:
    return sa.Column('created_by', sa.Integer(), sa.ForeignKey('employees.id', ondelete='SET NULL'), nullable=True)


def _time(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def upgrade() -> None:
    _limits()
    op.create_table(
        'data_sources',
        _id(),
        _of('organisation_id', 'organisations.id'),
        sa.Column('kind', sa.String(length=16), server_default='form', nullable=False),
        _of('form_id', 'forms.id'),
        _json('snapshot'),
        _time('refreshed_at'),
        _time('created_at'),
        sa.UniqueConstraint('organisation_id', 'form_id', name='uq_data_sources_organisation_form'),
    )
    op.create_table(
        'dashboards',
        _id(),
        _of('organisation_id', 'organisations.id'),
        sa.Column('name', sa.String(length=120), nullable=False),
        sa.Column('description', sa.String(length=500), nullable=True),
        _json('definition'),
        sa.Column('form_ids', postgresql.ARRAY(sa.Integer()), nullable=False),
        _created_by(),
        _time('created_at'),
        _time('updated_at'),
        sa.UniqueConstraint('id', 'organisation_id', name='uq_dashboards_id_organisation'),
    )
    op.create_index('ix_dashboards_organisation_id', 'dashboards', ['organisation_id'])
    op.create_table(
        'saved_queries',
        _id(),
        _of('organisation_id', 'organisations.id'),
        sa.Column('name', sa.String(length=120), nullable=False),
        _of('form_id', 'forms.id'),
        _json('definition'),
        _created_by(),
        _time('created_at'),
    )
    op.create_index('ix_saved_queries_organisation_form', 'saved_queries', ['organisation_id', 'form_id'])

    op.execute(rls.protect("data_sources"))
    op.execute(rls.protect("dashboards"))
    op.execute(rls.protect("saved_queries"))

    for action in ACTIONS:
        op.execute(
            f"INSERT INTO permissions (resource, action) SELECT 'dashboards', '{action}' "
            f"WHERE NOT EXISTS (SELECT 1 FROM permissions WHERE resource = 'dashboards' AND action = '{action}')"
        )
    op.execute(
        "INSERT INTO role_permissions (role_id, permission_id, updated_at) "
        "SELECT r.id, p.id, now() FROM roles r "
        "JOIN permissions p ON p.resource = 'dashboards' "
        "WHERE r.is_system AND NOT EXISTS ("
        "  SELECT 1 FROM role_permissions rp WHERE rp.role_id = r.id AND rp.permission_id = p.id)"
    )


def downgrade() -> None:
    _limits()
    op.execute(
        "DELETE FROM role_permissions WHERE permission_id IN "
        "(SELECT id FROM permissions WHERE resource = 'dashboards')"
    )
    op.execute("DELETE FROM permissions WHERE resource = 'dashboards'")
    # their indexes, policies and rights go with them
    op.drop_table('saved_queries')
    op.drop_table('dashboards')
    op.drop_table('data_sources')
