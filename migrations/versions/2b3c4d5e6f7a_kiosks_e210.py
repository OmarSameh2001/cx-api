"""kiosk tablets (E2.10, T2.10.18 and T2.10.19)

Revision ID: 2b3c4d5e6f7a
Revises: 1a2b3c4d5e6f
Create Date: 2026-12-10 00:00:00.000000

- kiosks: a tablet at a branch that takes responses to one form. Only hashes
  of its pairing code and device token are kept. It goes with its
  organisation, form or branch.
- submissions.kiosk_id and client_id: the kiosk a response came from and the
  id the tablet made for it; unique together, so a resend is kept once.
- kiosks read/create/update/delete join the permission catalogue and are
  granted to every organisation's admin role.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '2b3c4d5e6f7a'
down_revision: Union[str, Sequence[str], None] = '1a2b3c4d5e6f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACTIONS = ('read', 'create', 'update', 'delete')


def upgrade() -> None:
    op.create_table(
        'kiosks',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('organisation_id', sa.Integer(), sa.ForeignKey('organisations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('name', sa.String(length=120), nullable=False),
        sa.Column('form_id', sa.Integer(), sa.ForeignKey('forms.id', ondelete='CASCADE'), nullable=False),
        sa.Column('unit_id', sa.Integer(), sa.ForeignKey('units.id', ondelete='CASCADE'), nullable=False),
        sa.Column('reset_seconds', sa.Integer(), nullable=False, server_default='8'),
        sa.Column('idle_seconds', sa.Integer(), nullable=False, server_default='90'),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.text('true')),
        sa.Column('pairing_code_hash', sa.String(length=64), nullable=True, unique=True),
        sa.Column('pairing_expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('token_hash', sa.String(length=64), nullable=True, unique=True),
        sa.Column('paired_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('employees.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index('ix_kiosks_organisation_id', 'kiosks', ['organisation_id'])
    op.create_index('ix_kiosks_form_id', 'kiosks', ['form_id'])
    op.create_index('ix_kiosks_unit_id', 'kiosks', ['unit_id'])

    op.add_column('submissions', sa.Column('kiosk_id', sa.Integer(), sa.ForeignKey('kiosks.id', ondelete='SET NULL'), nullable=True))
    op.add_column('submissions', sa.Column('client_id', sa.String(length=64), nullable=True))
    op.create_index('ix_submissions_kiosk_id', 'submissions', ['kiosk_id'])
    op.create_index('uq_submissions_kiosk_client', 'submissions', ['kiosk_id', 'client_id'], unique=True,
                    postgresql_where=sa.text('client_id IS NOT NULL'))

    bind = op.get_bind()
    for action in ACTIONS:
        bind.execute(sa.text(
            "INSERT INTO permissions (resource, action) SELECT 'kiosks', :a "
            "WHERE NOT EXISTS (SELECT 1 FROM permissions WHERE resource = 'kiosks' AND action = :a)"
        ).bindparams(a=action))
    bind.execute(sa.text(
        "INSERT INTO role_permissions (role_id, permission_id, updated_at) "
        "SELECT r.id, p.id, now() FROM roles r "
        "JOIN permissions p ON p.resource = 'kiosks' "
        "WHERE r.is_system AND NOT EXISTS ("
        "  SELECT 1 FROM role_permissions rp WHERE rp.role_id = r.id AND rp.permission_id = p.id)"
    ))


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(
        "DELETE FROM role_permissions WHERE permission_id IN "
        "(SELECT id FROM permissions WHERE resource = 'kiosks')"
    ))
    bind.execute(sa.text("DELETE FROM permissions WHERE resource = 'kiosks'"))
    op.drop_index('uq_submissions_kiosk_client', table_name='submissions')
    op.drop_index('ix_submissions_kiosk_id', table_name='submissions')
    op.drop_column('submissions', 'client_id')
    op.drop_column('submissions', 'kiosk_id')
    op.drop_index('ix_kiosks_unit_id', table_name='kiosks')
    op.drop_index('ix_kiosks_form_id', table_name='kiosks')
    op.drop_index('ix_kiosks_organisation_id', table_name='kiosks')
    op.drop_table('kiosks')
