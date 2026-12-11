"""when a respondent accepted the form's consent notice (E2.11, T2.11.10)

Revision ID: 6f7a8b9c0d1e
Revises: 5e6f7a8b9c0d
Create Date: 2026-12-11 12:00:00.000000

- submissions.consent_accepted_at: set by the server when the response was
  handed in with the consent box ticked; null when there was no notice or it
  was not ticked.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '6f7a8b9c0d1e'
down_revision: Union[str, Sequence[str], None] = '5e6f7a8b9c0d'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('submissions', sa.Column('consent_accepted_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column('submissions', 'consent_accepted_at')
