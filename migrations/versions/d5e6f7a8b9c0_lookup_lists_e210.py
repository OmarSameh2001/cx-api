"""answer lists for picker questions (E2.10, T2.10.10)

Revision ID: d5e6f7a8b9c0
Revises: c4d5e6f7a8b9
Create Date: 2026-12-09 00:00:00.000000

- lookup_lists: an organisation's own answer lists for picker questions
  (product lines, departments, regions...). Items are JSON: a code, kept with
  each answer, and its English and Arabic labels. Names are unique within an
  organisation; a list goes with its organisation.
- lookup_lists read/create/update/delete join the permission catalogue and
  are granted to every organisation's admin role.

Country and city pickers need no table: their data ships with the app
(common/data/places). Nothing existing changes.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'd5e6f7a8b9c0'
down_revision: Union[str, Sequence[str], None] = 'c4d5e6f7a8b9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACTIONS = ('read', 'create', 'update', 'delete')


def upgrade() -> None:
    op.create_table(
        'lookup_lists',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('organisation_id', sa.Integer(), sa.ForeignKey('organisations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('name', sa.String(length=120), nullable=False),
        sa.Column('items', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('employees.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('organisation_id', 'name', name='uq_lookup_lists_organisation_name'),
    )
    op.create_index('ix_lookup_lists_organisation_id', 'lookup_lists', ['organisation_id'])

    bind = op.get_bind()
    for action in ACTIONS:
        bind.execute(sa.text(
            "INSERT INTO permissions (resource, action) SELECT 'lookup_lists', :a "
            "WHERE NOT EXISTS (SELECT 1 FROM permissions WHERE resource = 'lookup_lists' AND action = :a)"
        ).bindparams(a=action))
    bind.execute(sa.text(
        "INSERT INTO role_permissions (role_id, permission_id, updated_at) "
        "SELECT r.id, p.id, now() FROM roles r "
        "JOIN permissions p ON p.resource = 'lookup_lists' "
        "WHERE r.is_system AND NOT EXISTS ("
        "  SELECT 1 FROM role_permissions rp WHERE rp.role_id = r.id AND rp.permission_id = p.id)"
    ))


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(
        "DELETE FROM role_permissions WHERE permission_id IN "
        "(SELECT id FROM permissions WHERE resource = 'lookup_lists')"
    ))
    bind.execute(sa.text("DELETE FROM permissions WHERE resource = 'lookup_lists'"))
    op.drop_index('ix_lookup_lists_organisation_id', table_name='lookup_lists')
    op.drop_table('lookup_lists')
