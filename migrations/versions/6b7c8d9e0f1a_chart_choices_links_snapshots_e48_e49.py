"""chart choices of a form (E4.8); links, files, schedules and snapshots of dashboards (E4.9)

Revision ID: 6b7c8d9e0f1a
Revises: 5a6b7c8d9e0f
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from migrations import rls

revision: str = "6b7c8d9e0f1a"
down_revision: Union[str, Sequence[str], None] = "5a6b7c8d9e0f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("dashboard_links", "dashboard_files", "dashboard_schedules", "dashboard_snapshots")
DUE_SCHEDULE, DUE_SNAPSHOT = sa.text("is_active"), sa.text("status = 'pending'")


def _time(name: str, **more) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), **{"nullable": False, **more})


def _now(name: str) -> sa.Column:
    return _time(name, server_default=sa.func.now())


def _json(name: str, **more) -> sa.Column:
    return sa.Column(name, postgresql.JSONB(astext_type=sa.Text()), **more)


def _person(name: str, **more) -> sa.Column:
    return sa.Column(name, sa.Integer(), sa.ForeignKey("employees.id", ondelete="CASCADE"), **{"nullable": False, **more})


def _of_dashboard(table: str) -> list:
    return [
        sa.Column("organisation_id", sa.Integer(), nullable=False),
        sa.Column("dashboard_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["dashboard_id", "organisation_id"], ["dashboards.id", "dashboards.organisation_id"],
            ondelete="CASCADE", name=f"fk_{table}_dashboard",
        ),
    ]


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")
    op.add_column("forms", _json("chart_choices"))

    op.create_table(
        "dashboard_links",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        *_of_dashboard("dashboard_links"),
        _person("created_by"),
        _time("expires_at"),
        _now("created_at"),
    )
    op.create_table(
        "dashboard_files",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        *_of_dashboard("dashboard_files"),
        _person("employee_id"),
        sa.Column("format", sa.String(8), nullable=False),
        sa.Column("query", sa.String(4000), nullable=False),
        sa.Column("locale", sa.String(8), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("access", sa.String(24)),
        sa.Column("content", sa.LargeBinary()),
        _now("created_at"),
        sa.CheckConstraint("format IN ('png', 'pdf')", name="ck_dashboard_files_format"),
        sa.CheckConstraint("status IN ('pending', 'running', 'done', 'failed')", name="ck_dashboard_files_status"),
    )
    op.create_table(
        "dashboard_schedules",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        *_of_dashboard("dashboard_schedules"),
        _person("created_by"),
        sa.Column("frequency", sa.String(8), nullable=False),
        sa.Column("day", sa.SmallInteger()),
        sa.Column("hour", sa.SmallInteger(), nullable=False),
        sa.Column("period", sa.String(8), nullable=False),
        sa.Column("recipient_ids", postgresql.ARRAY(sa.Integer()), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        _time("next_run_at"),
        _time("last_run_at", nullable=True),
        _now("created_at"),
        sa.CheckConstraint("frequency IN ('daily', 'weekly', 'monthly')", name="ck_dashboard_schedules_frequency"),
        sa.CheckConstraint("period IN ('all', 'day', 'week', 'month')", name="ck_dashboard_schedules_period"),
        sa.CheckConstraint("hour BETWEEN 0 AND 23", name="ck_dashboard_schedules_hour"),
        sa.CheckConstraint(
            "CASE frequency WHEN 'daily' THEN day IS NULL WHEN 'weekly' THEN day IS NOT NULL AND day BETWEEN 0 AND 6 "
            "ELSE day IS NOT NULL AND day BETWEEN 1 AND 28 END",
            name="ck_dashboard_schedules_day",
        ),
    )
    op.create_index(
        "ix_dashboard_schedules_due", "dashboard_schedules", ["organisation_id", "next_run_at", "id"],
        postgresql_where=DUE_SCHEDULE,
    )
    op.create_table(
        "dashboard_snapshots",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        *_of_dashboard("dashboard_snapshots"),
        sa.Column("schedule_id", sa.Integer(), sa.ForeignKey("dashboard_schedules.id", ondelete="SET NULL")),
        _person("recipient_id"),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.SmallInteger(), nullable=False),
        _time("next_attempt_at"),
        sa.Column("period_from", sa.Date()),
        sa.Column("period_to", sa.Date()),
        _json("definition"),
        _json("answers"),
        _time("taken_at", nullable=True),
        _now("created_at"),
        sa.CheckConstraint("status IN ('pending', 'done', 'skipped', 'failed')", name="ck_dashboard_snapshots_status"),
    )
    op.create_index(
        "ix_dashboard_snapshots_due", "dashboard_snapshots", ["organisation_id", "next_attempt_at", "id"],
        postgresql_where=DUE_SNAPSHOT,
    )
    op.create_index("ix_dashboard_snapshots_schedule_id", "dashboard_snapshots", ["schedule_id"])
    for table in TABLES:
        op.create_index(f"ix_{table}_dashboard_id", table, ["dashboard_id"])
    op.execute(rls.protect("dashboard_links"))
    op.execute(rls.protect("dashboard_files"))
    op.execute(rls.protect("dashboard_schedules"))
    op.execute(rls.protect("dashboard_snapshots"))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    for table in reversed(TABLES):
        op.drop_table(table)
    op.drop_column("forms", "chart_choices")
