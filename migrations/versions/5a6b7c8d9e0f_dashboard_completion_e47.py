"""sharing, calculated measures and places of units (E4.7)

New dashboards are private until they are shared. Those there are keep
today's rule: open to whoever sees one of their sources ("data").

Revision ID: 5a6b7c8d9e0f
Revises: 4f5a6b7c8d9e
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from migrations import rls

revision: str = "5a6b7c8d9e0f"
down_revision: Union[str, Sequence[str], None] = "4f5a6b7c8d9e"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _time(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")
    op.add_column("units", sa.Column("latitude", sa.Float()))
    op.add_column("units", sa.Column("longitude", sa.Float()))
    op.create_check_constraint("ck_units_whole_place", "units", "(latitude IS NULL) = (longitude IS NULL)")
    op.create_check_constraint(
        "ck_units_place_on_earth", "units", "latitude BETWEEN -90 AND 90 AND longitude BETWEEN -180 AND 180",
    )

    # the rows there are get "data", every later one "private"
    op.add_column("dashboards", sa.Column("visibility", sa.String(16), server_default="data", nullable=False))
    op.alter_column("dashboards", "visibility", server_default="private")
    op.create_check_constraint("ck_dashboards_visibility", "dashboards", "visibility IN ('private', 'data')")

    op.create_table(
        "dashboard_shares",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("organisation_id", sa.Integer(), nullable=False),
        sa.Column("dashboard_id", sa.Integer(), nullable=False),
        sa.Column("role_id", sa.Integer(), sa.ForeignKey("roles.id", ondelete="CASCADE")),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("employees.id", ondelete="CASCADE")),
        sa.Column("unit_id", sa.Integer(), sa.ForeignKey("units.id", ondelete="CASCADE")),
        sa.Column("can_edit", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["dashboard_id", "organisation_id"], ["dashboards.id", "dashboards.organisation_id"],
            ondelete="CASCADE", name="fk_dashboard_shares_dashboard",
        ),
        sa.CheckConstraint("num_nonnulls(role_id, employee_id, unit_id) = 1", name="ck_dashboard_shares_one_target"),
        *(sa.UniqueConstraint("dashboard_id", f"{kind}_id", name=f"uq_dashboard_shares_{kind}")
          for kind in ("role", "employee", "unit")),
    )
    for kind in ("role", "employee", "unit"):
        op.create_index(f"ix_dashboard_shares_{kind}_id", "dashboard_shares", [f"{kind}_id"])
    op.execute(rls.protect("dashboard_shares"))

    op.create_table(
        "calculated_measures",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("organisation_id", sa.Integer(), sa.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("form_id", sa.Integer(), sa.ForeignKey("forms.id", ondelete="CASCADE")),
        sa.Column("source_key", sa.String(40)),
        sa.Column("definition", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("employees.id", ondelete="SET NULL")),
        _time("created_at"),
        _time("updated_at"),
        sa.CheckConstraint("(form_id IS NULL) <> (source_key IS NULL)", name="ck_calculated_measures_one_source"),
    )
    op.create_index("ix_calculated_measures_form_id", "calculated_measures", ["form_id"])
    op.create_index("ix_calculated_measures_organisation_form", "calculated_measures", ["organisation_id", "form_id"])
    op.execute(rls.protect("calculated_measures"))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    # a private dashboard would be open to others for the API from before, and
    # one with a new kind of chart or a calculated measure can't be read by it
    op.execute("DELETE FROM dashboards WHERE visibility = 'private'")
    new = "'[\"stacked_bar\", \"nps\", \"heatmap\", \"funnel\", \"scatter\", \"map\"]'::jsonb"
    op.execute(
        "DELETE FROM dashboards WHERE EXISTS (SELECT 1 FROM jsonb_array_elements(definition->'widgets') w "
        f"WHERE {new} @> (w->'chart'->'type') "
        "OR w->'chart'->'query'->'measures' @> '[{\"agg\": \"calculated\"}]'::jsonb)"
    )
    op.execute(
        f"DELETE FROM saved_queries WHERE {new} @> (definition->'type') "
        "OR definition->'query'->'measures' @> '[{\"agg\": \"calculated\"}]'::jsonb"
    )
    op.drop_table("calculated_measures")
    op.drop_table("dashboard_shares")
    op.drop_constraint("ck_dashboards_visibility", "dashboards")
    op.drop_column("dashboards", "visibility")
    op.drop_constraint("ck_units_place_on_earth", "units")
    op.drop_constraint("ck_units_whole_place", "units")
    op.drop_column("units", "longitude")
    op.drop_column("units", "latitude")
