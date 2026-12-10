"""the organisation's colours on respondent pages (E2.10, T2.10.16)

Revision ID: f7a8b9c0d1e2
Revises: e6f7a8b9c0d1
Create Date: 2026-12-10 00:00:00.000000

- organisations.branding: JSON, {} by default: the primary and background
  colours the organisation's respondent pages take, with its logo (already
  stored) and name. A form's own theme colours win over them. Nothing
  existing changes: every organisation starts with none, as today.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'f7a8b9c0d1e2'
down_revision: Union[str, Sequence[str], None] = 'e6f7a8b9c0d1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'organisations',
        sa.Column('branding', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default='{}'),
    )


def downgrade() -> None:
    op.drop_column('organisations', 'branding')
