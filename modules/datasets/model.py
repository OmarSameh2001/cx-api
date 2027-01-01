from datetime import datetime
from typing import Optional

from sqlalchemy import (
    CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, Integer, String, Text, UniqueConstraint, func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from db import Base


class Dataset(Base):
    """Data from outside that charts can be made of (E4.6). A file's and a
    URL's rows are copied into dataset_rows; a database's stay where they are
    and are read when a chart asks."""
    __tablename__ = "datasets"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    # [{"key", "name", "type"}]: `name` is the column's own, `key` what a query calls it
    columns: Mapped[list] = mapped_column(JSONB, nullable=False)
    # the roles that may chart it, beside whoever holds datasets:update
    role_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer), nullable=False)
    # a URL's {"host", "records_path"}, a database's {"host", "port",
    # "database", "username", "table", "verify_tls"}; a file's {"file_name"}
    config: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # the whole URL (it may hold a token) or the password, sealed
    secret_encrypted: Mapped[Optional[str]] = mapped_column(Text)
    row_count: Mapped[Optional[int]] = mapped_column(Integer)
    # the columns charts may still ask for that went or changed type:
    # [{"key", "name", "type", "problem": "missing" | "type"}]
    drift: Mapped[list] = mapped_column(JSONB, nullable=False)
    refreshed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint("kind IN ('file', 'url', 'postgres', 'mysql')", name="ck_datasets_kind"),
        # what a row's (dataset_id, organisation_id) refers to
        UniqueConstraint("id", "organisation_id", name="uq_datasets_id_organisation"),
        Index("uq_datasets_organisation_name", "organisation_id", func.lower(name), unique=True),
    )


class DatasetRow(Base):
    """One row: its values by column key. A column with no value has no key."""
    __tablename__ = "dataset_rows"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(nullable=False)
    dataset_id: Mapped[int] = mapped_column(nullable=False)
    data: Mapped[dict] = mapped_column(JSONB, nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ["dataset_id", "organisation_id"], ["datasets.id", "datasets.organisation_id"],
            ondelete="CASCADE", name="fk_dataset_rows_dataset",
        ),
        Index("ix_dataset_rows_dataset", "dataset_id", "id"),
    )
