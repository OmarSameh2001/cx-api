"""a business calendar for a unit (E4.2a)

Revision ID: 0b1c2d3e4f5a
Revises: 9a0b1c2d3e4f
Create Date: 2027-01-01 12:00:00.000000

- business_calendars: `unit_id`, empty for the organisation's own. The one row
  per organisation becomes two partial unique indexes: one organisation row,
  one row per unit. cx_app may delete, which returns a unit to the
  organisation's.

Deploy the API with it: an older one can no longer save a calendar (its ON
CONFLICT finds no index), and would take a unit's row for the organisation's
once there is one. The foreign key needs a short lock on units, which is given
up on after half a second of waiting for it.

The downgrade deletes the units' calendars first.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0b1c2d3e4f5a'
down_revision: Union[str, Sequence[str], None] = '9a0b1c2d3e4f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = 'business_calendars'


def _limits() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")


def upgrade() -> None:
    _limits()
    op.add_column(TABLE, sa.Column('unit_id', sa.Integer(), nullable=True))
    op.create_foreign_key('fk_business_calendars_unit', TABLE, 'units', ['unit_id'], ['id'], ondelete='CASCADE')
    op.drop_constraint('uq_business_calendars_organisation', TABLE, type_='unique')
    op.create_index(
        'uq_business_calendars_organisation', TABLE, ['organisation_id'], unique=True,
        postgresql_where=sa.text('unit_id IS NULL'),
    )
    op.create_index(
        'uq_business_calendars_unit', TABLE, ['unit_id'], unique=True,
        postgresql_where=sa.text('unit_id IS NOT NULL'),
    )
    op.execute("GRANT DELETE ON public.business_calendars TO cx_app")


def downgrade() -> None:
    _limits()
    op.execute("REVOKE DELETE ON public.business_calendars FROM cx_app")
    op.execute("DELETE FROM business_calendars WHERE unit_id IS NOT NULL")
    op.drop_index('uq_business_calendars_unit', table_name=TABLE)
    op.drop_index('uq_business_calendars_organisation', table_name=TABLE)
    op.drop_constraint('fk_business_calendars_unit', TABLE, type_='foreignkey')
    op.drop_column(TABLE, 'unit_id')
    op.create_unique_constraint('uq_business_calendars_organisation', TABLE, ['organisation_id'])
