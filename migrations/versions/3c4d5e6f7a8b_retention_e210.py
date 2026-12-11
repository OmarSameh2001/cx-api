"""data retention per organisation (E2.10, T2.10.24)

Revision ID: 3c4d5e6f7a8b
Revises: 2b3c4d5e6f7a
Create Date: 2026-12-11 00:00:00.000000

- organisations.retention_days: responses older than this many days (30 to
  36500) are deleted or anonymised by the daily job; null keeps them for
  ever, as today, so nothing existing changes.
- organisations.retention_action: "delete" or "anonymise" (default).
- submissions.anonymised_at: when a response was anonymised, so the job and
  an erase never do it twice.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '3c4d5e6f7a8b'
down_revision: Union[str, Sequence[str], None] = '2b3c4d5e6f7a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('organisations', sa.Column('retention_days', sa.Integer(), nullable=True))
    op.add_column(
        'organisations',
        sa.Column('retention_action', sa.String(length=16), nullable=False, server_default='anonymise'),
    )
    op.create_check_constraint(
        'ck_organisations_retention_days', 'organisations',
        'retention_days IS NULL OR (retention_days >= 30 AND retention_days <= 36500)',
    )
    op.create_check_constraint(
        'ck_organisations_retention_action', 'organisations',
        "retention_action IN ('delete', 'anonymise')",
    )
    op.add_column('submissions', sa.Column('anonymised_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column('submissions', 'anonymised_at')
    op.drop_constraint('ck_organisations_retention_action', 'organisations', type_='check')
    op.drop_constraint('ck_organisations_retention_days', 'organisations', type_='check')
    op.drop_column('organisations', 'retention_action')
    op.drop_column('organisations', 'retention_days')
