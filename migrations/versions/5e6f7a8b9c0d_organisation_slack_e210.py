"""per-organisation Slack webhook (E2.10, T2.10.24b)

Revision ID: 5e6f7a8b9c0d
Revises: 4d5e6f7a8b9c
Create Date: 2026-12-11 00:00:00.000000

- organisations.slack_webhook_encrypted: the organisation's own Slack
  incoming-webhook URL, encrypted (common.services.secrets) and sealed to the
  organisation. Null = no Slack alerts. Never returned by the API.
- organisations.slack_webhook_hint: the last four characters, to show it masked.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '5e6f7a8b9c0d'
down_revision: Union[str, Sequence[str], None] = '4d5e6f7a8b9c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('organisations', sa.Column('slack_webhook_encrypted', sa.Text(), nullable=True))
    op.add_column('organisations', sa.Column('slack_webhook_hint', sa.String(length=8), nullable=True))


def downgrade() -> None:
    op.drop_column('organisations', 'slack_webhook_hint')
    op.drop_column('organisations', 'slack_webhook_encrypted')
