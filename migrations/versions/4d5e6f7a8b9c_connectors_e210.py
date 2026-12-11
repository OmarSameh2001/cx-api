"""connectors to outside systems (E2.10, T2.10.20)

Revision ID: 4d5e6f7a8b9c
Revises: 3c4d5e6f7a8b
Create Date: 2026-12-11 00:00:00.000000

- connections: an organisation's link to an outside system (Odoo first): the
  address, the provider's settings and the credential, stored encrypted. It
  goes with its organisation.
- connector_links: one customer response on its way to one connection, with
  its state, retries and the ids made on the other side. Unique per
  connection and response, so a response is sent once. It goes with its
  connection, organisation or response.
- connectors read/create/update/delete join the permission catalogue and are
  granted to every organisation's admin role.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = '4d5e6f7a8b9c'
down_revision: Union[str, Sequence[str], None] = '3c4d5e6f7a8b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACTIONS = ('read', 'create', 'update', 'delete')


def upgrade() -> None:
    op.create_table(
        'connections',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('organisation_id', sa.Integer(), sa.ForeignKey('organisations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('provider', sa.String(length=32), nullable=False),
        sa.Column('name', sa.String(length=120), nullable=False),
        sa.Column('base_url', sa.String(length=512), nullable=False),
        sa.Column('config', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column('form_ids', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('enabled', sa.Boolean(), nullable=False, server_default=sa.text('true')),
        sa.Column('secret_encrypted', sa.Text(), nullable=False),
        sa.Column('secret_hint', sa.String(length=8), nullable=False, server_default=''),
        sa.Column('last_check_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_check_ok', sa.Boolean(), nullable=True),
        sa.Column('last_check_error', sa.String(length=64), nullable=True),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('employees.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index('ix_connections_organisation_id', 'connections', ['organisation_id'])

    op.create_table(
        'connector_links',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('organisation_id', sa.Integer(), sa.ForeignKey('organisations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('connection_id', sa.Integer(), sa.ForeignKey('connections.id', ondelete='CASCADE'), nullable=False),
        sa.Column('submission_id', sa.Integer(), sa.ForeignKey('submissions.id', ondelete='CASCADE'), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False, server_default='pending'),
        sa.Column('attempts', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('last_error', sa.String(length=120), nullable=True),
        sa.Column('external', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint('connection_id', 'submission_id', name='uq_connector_links_connection_submission'),
        sa.CheckConstraint(
            "status IN ('pending', 'sending', 'sent', 'failed', 'skipped')", name='ck_connector_links_status'
        ),
    )
    op.create_index('ix_connector_links_organisation_id', 'connector_links', ['organisation_id'])
    op.create_index('ix_connector_links_connection_id', 'connector_links', ['connection_id'])
    op.create_index('ix_connector_links_submission_id', 'connector_links', ['submission_id'])
    op.create_index('ix_connector_links_due', 'connector_links', ['next_attempt_at'],
                    postgresql_where=sa.text("status IN ('pending', 'sending')"))

    bind = op.get_bind()
    for action in ACTIONS:
        bind.execute(sa.text(
            "INSERT INTO permissions (resource, action) SELECT 'connectors', :a "
            "WHERE NOT EXISTS (SELECT 1 FROM permissions WHERE resource = 'connectors' AND action = :a)"
        ).bindparams(a=action))
    bind.execute(sa.text(
        "INSERT INTO role_permissions (role_id, permission_id, updated_at) "
        "SELECT r.id, p.id, now() FROM roles r "
        "JOIN permissions p ON p.resource = 'connectors' "
        "WHERE r.is_system AND NOT EXISTS ("
        "  SELECT 1 FROM role_permissions rp WHERE rp.role_id = r.id AND rp.permission_id = p.id)"
    ))


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(
        "DELETE FROM role_permissions WHERE permission_id IN "
        "(SELECT id FROM permissions WHERE resource = 'connectors')"
    ))
    bind.execute(sa.text("DELETE FROM permissions WHERE resource = 'connectors'"))
    op.drop_index('ix_connector_links_due', table_name='connector_links')
    op.drop_index('ix_connector_links_submission_id', table_name='connector_links')
    op.drop_index('ix_connector_links_connection_id', table_name='connector_links')
    op.drop_index('ix_connector_links_organisation_id', table_name='connector_links')
    op.drop_table('connector_links')
    op.drop_index('ix_connections_organisation_id', table_name='connections')
    op.drop_table('connections')
