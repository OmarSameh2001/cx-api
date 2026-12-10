"""answer list names unique whatever their case (E2.10 review)

Revision ID: e6f7a8b9c0d1
Revises: d5e6f7a8b9c0
Create Date: 2026-12-10 00:00:00.000000

The app already refuses "products" next to "Products", but the database only
refused the exact same name, so two requests at the same moment could make
both. The unique constraint on (organisation_id, name) becomes a unique index
on (organisation_id, lower(name)). Fails if an organisation already has two
lists whose names differ only in case (none should: the app refuses them).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'e6f7a8b9c0d1'
down_revision: Union[str, Sequence[str], None] = 'd5e6f7a8b9c0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_constraint('uq_lookup_lists_organisation_name', 'lookup_lists', type_='unique')
    op.create_index(
        'uq_lookup_lists_organisation_lower_name', 'lookup_lists',
        ['organisation_id', sa.text('lower(name)')], unique=True,
    )


def downgrade() -> None:
    op.drop_index('uq_lookup_lists_organisation_lower_name', table_name='lookup_lists')
    op.create_unique_constraint('uq_lookup_lists_organisation_name', 'lookup_lists', ['organisation_id', 'name'])
