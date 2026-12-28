"""cx_system may read which migration the database is at

Revision ID: 7e8f9a0b1c2d
Revises: 6d7e8f9a0b1c
Create Date: 2026-12-28 00:00:00.000000

The health page (GET /system/health) compares it with the code's newest one.
The table holds that one name and nothing of any organisation. cx_app, which
serves everybody else, still can't read it.
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = '7e8f9a0b1c2d'
down_revision: Union[str, Sequence[str], None] = '6d7e8f9a0b1c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("GRANT SELECT ON public.alembic_version TO cx_system")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("REVOKE SELECT ON public.alembic_version FROM cx_system")
