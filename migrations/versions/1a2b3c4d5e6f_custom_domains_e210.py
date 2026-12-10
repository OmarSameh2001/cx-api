"""custom domains for respondent pages (E2.10, T2.10.17)

Revision ID: 1a2b3c4d5e6f
Revises: f7a8b9c0d1e2
Create Date: 2026-12-10 00:00:00.000000

- custom_domains: an organisation's own domain (forms.acme.com) for its
  respondent pages, added to the cx-front project on Vercel. Pending until
  Vercel finds its DNS records, then verified. A hostname belongs to one
  organisation (unique), and goes with it. Nothing existing changes.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '1a2b3c4d5e6f'
down_revision: Union[str, Sequence[str], None] = 'f7a8b9c0d1e2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'custom_domains',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('organisation_id', sa.Integer(), sa.ForeignKey('organisations.id', ondelete='CASCADE'), nullable=False),
        sa.Column('hostname', sa.String(length=253), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False, server_default='pending'),
        sa.Column('records', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('employees.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('checked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('verified_at', sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint('hostname', name='custom_domains_hostname_key'),
        sa.CheckConstraint("status IN ('pending', 'verified')", name='ck_custom_domains_status'),
    )
    op.create_index('ix_custom_domains_organisation_id', 'custom_domains', ['organisation_id'])


def downgrade() -> None:
    op.drop_index('ix_custom_domains_organisation_id', table_name='custom_domains')
    op.drop_table('custom_domains')
