"""datasets, and dashboards on more than forms (E4.6)

`form_id` of data_sources and saved_queries becomes optional: what is on
another source has its key ("table:4") in `source_key`. Rows of forms stay as
they are, so an API from before keeps working.

Revision ID: 4f5a6b7c8d9e
Revises: 3e4f5a6b7c8d
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from migrations import rls

revision: str = "4f5a6b7c8d9e"
down_revision: Union[str, Sequence[str], None] = "3e4f5a6b7c8d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACTIONS = ("read", "update", "delete")


def _json(name: str) -> sa.Column:
    return sa.Column(name, postgresql.JSONB(astext_type=sa.Text()), nullable=False)


def _time(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute("SET LOCAL idle_in_transaction_session_timeout = '5s'")
    op.create_table(
        "datasets",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("organisation_id", sa.Integer(), sa.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        _json("columns"),
        sa.Column("role_ids", postgresql.ARRAY(sa.Integer()), nullable=False),
        _json("config"),
        sa.Column("secret_encrypted", sa.Text()),
        sa.Column("row_count", sa.Integer()),
        _json("drift"),
        _time("refreshed_at"),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("employees.id", ondelete="SET NULL")),
        _time("created_at"),
        _time("updated_at"),
        sa.CheckConstraint("kind IN ('file', 'url', 'postgres', 'mysql')", name="ck_datasets_kind"),
        sa.UniqueConstraint("id", "organisation_id", name="uq_datasets_id_organisation"),
    )
    op.create_index("uq_datasets_organisation_name", "datasets", ["organisation_id", sa.text("lower(name)")], unique=True)
    op.create_table(
        "dataset_rows",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("organisation_id", sa.Integer(), nullable=False),
        sa.Column("dataset_id", sa.Integer(), nullable=False),
        _json("data"),
        sa.ForeignKeyConstraint(
            ["dataset_id", "organisation_id"], ["datasets.id", "datasets.organisation_id"],
            ondelete="CASCADE", name="fk_dataset_rows_dataset",
        ),
    )
    op.create_index("ix_dataset_rows_dataset", "dataset_rows", ["dataset_id", "id"])
    op.execute(rls.protect("datasets"))
    op.execute(rls.protect("dataset_rows"))

    op.add_column("dashboards", sa.Column(
        "source_keys", postgresql.ARRAY(sa.String(40)), server_default=sa.text("'{}'"), nullable=False,
    ))
    for table in ("data_sources", "saved_queries"):
        op.alter_column(table, "form_id", nullable=True)
        op.add_column(table, sa.Column("source_key", sa.String(40)))
        op.create_check_constraint(f"ck_{table}_one_source", table, "(form_id IS NULL) <> (source_key IS NULL)")
    op.create_unique_constraint("uq_data_sources_organisation_key", "data_sources", ["organisation_id", "source_key"])

    for action in ACTIONS:
        op.execute(
            f"INSERT INTO permissions (resource, action) SELECT 'datasets', '{action}' "
            f"WHERE NOT EXISTS (SELECT 1 FROM permissions WHERE resource = 'datasets' AND action = '{action}')"
        )
    op.execute(
        "INSERT INTO role_permissions (role_id, permission_id, updated_at) "
        "SELECT r.id, p.id, now() FROM roles r JOIN permissions p ON p.resource = 'datasets' "
        "WHERE r.is_system AND NOT EXISTS ("
        "  SELECT 1 FROM role_permissions rp WHERE rp.role_id = r.id AND rp.permission_id = p.id)"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '500ms'")
    op.execute(
        "DELETE FROM role_permissions WHERE permission_id IN (SELECT id FROM permissions WHERE resource = 'datasets')"
    )
    op.execute("DELETE FROM permissions WHERE resource = 'datasets'")
    # dashboards with charts on the other sources can't be read by the API from before
    op.execute("DELETE FROM dashboards WHERE source_keys <> '{}'")
    op.drop_constraint("uq_data_sources_organisation_key", "data_sources")
    for table in ("saved_queries", "data_sources"):
        op.execute(f"DELETE FROM {table} WHERE form_id IS NULL")
        op.drop_constraint(f"ck_{table}_one_source", table)
        op.drop_column(table, "source_key")
        op.alter_column(table, "form_id", nullable=False)
    op.drop_column("dashboards", "source_keys")
    op.drop_table("dataset_rows")
    op.drop_table("datasets")
