"""workflows and their versions (E3.3, T3.3.2)

Revision ID: 0d1e2f3a4b5c
Revises: 9c0d1e2f3a4b
Create Date: 2026-12-24 00:00:00.000000

- workflows: an organisation's workflows, each with its draft document and
  the published version that runs.
- workflow_versions: what was published. The API can add one but not change
  or delete it: instances stay on the version they started with.
- Row-level security on both. A version belongs to its workflow's
  organisation.
- workflows read/update/publish join the permission catalogue and are granted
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
revision: str = '0d1e2f3a4b5c'
down_revision: Union[str, Sequence[str], None] = '9c0d1e2f3a4b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACTIONS = ('read', 'update', 'publish')


def _limits() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")


def upgrade() -> None:
    _limits()
    op.create_table(
        'workflows',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('organisation_id', sa.Integer(), sa.ForeignKey('organisations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('name', sa.String(length=120), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('status', sa.String(length=16), nullable=False, server_default='draft'),
        sa.Column('draft', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('current_version_id', sa.Integer(), nullable=True),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('employees.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("status IN ('draft', 'live', 'retired')", name='ck_workflows_status'),
    )
    op.create_index('ix_workflows_organisation_status', 'workflows', ['organisation_id', 'status'])

    op.create_table(
        'workflow_versions',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('workflow_id', sa.Integer(), sa.ForeignKey('workflows.id', ondelete='CASCADE'), nullable=False),
        sa.Column('number', sa.Integer(), nullable=False),
        sa.Column('document', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('published_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('published_by', sa.Integer(), sa.ForeignKey('employees.id', ondelete='SET NULL'), nullable=True),
        sa.UniqueConstraint('workflow_id', 'number', name='uq_workflow_versions_workflow_number'),
    )
    op.create_foreign_key(
        'fk_workflows_current_version_id', 'workflows', 'workflow_versions',
        ['current_version_id'], ['id'], ondelete='SET NULL',
    )

    op.execute(rls.protect("workflows", ("SELECT", "INSERT", "UPDATE")))
    op.execute(rls.protect("workflow_versions", ("SELECT", "INSERT")))

    for action in ACTIONS:
        op.execute(
            f"INSERT INTO permissions (resource, action) SELECT 'workflows', '{action}' "
            f"WHERE NOT EXISTS (SELECT 1 FROM permissions WHERE resource = 'workflows' AND action = '{action}')"
        )
    op.execute(
        "INSERT INTO role_permissions (role_id, permission_id, updated_at) "
        "SELECT r.id, p.id, now() FROM roles r "
        "JOIN permissions p ON p.resource = 'workflows' "
        "WHERE r.is_system AND NOT EXISTS ("
        "  SELECT 1 FROM role_permissions rp WHERE rp.role_id = r.id AND rp.permission_id = p.id)"
    )


def downgrade() -> None:
    _limits()
    op.execute(
        "DELETE FROM role_permissions WHERE permission_id IN "
        "(SELECT id FROM permissions WHERE resource = 'workflows')"
    )
    op.execute("DELETE FROM permissions WHERE resource = 'workflows'")
    # their policies and rights go with them
    op.drop_constraint('fk_workflows_current_version_id', 'workflows', type_='foreignkey')
    op.drop_table('workflow_versions')
    op.drop_index('ix_workflows_organisation_status', table_name='workflows')
    op.drop_table('workflows')
