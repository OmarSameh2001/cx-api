from datetime import datetime
from typing import Optional

from sqlalchemy import (
    DateTime, ForeignKey, ForeignKeyConstraint, Index, String, Text, UniqueConstraint, func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from db import Base


class DataTable(Base):
    """A table an organisation defines for its workflows (T3.4.5)."""
    __tablename__ = "data_tables"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    # a Table document, table/1.0 (modules/schemas/dto.py)
    definition: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        # what a row's (table_id, organisation_id) refers to
        UniqueConstraint("id", "organisation_id", name="uq_data_tables_id_organisation"),
        Index("uq_data_tables_organisation_name", "organisation_id", func.lower(name), unique=True),
    )


class DataTableVersion(Base):
    """What a table's columns and access were (T4.3.5): one for each change of
    its definition, never changed afterwards."""
    __tablename__ = "data_table_versions"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(nullable=False)
    table_id: Mapped[int] = mapped_column(nullable=False)
    number: Mapped[int] = mapped_column(nullable=False)
    definition: Mapped[dict] = mapped_column(JSONB, nullable=False)
    changed_by: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ["table_id", "organisation_id"], ["data_tables.id", "data_tables.organisation_id"],
            ondelete="CASCADE", name="fk_data_table_versions_table",
        ),
        UniqueConstraint("table_id", "number", name="uq_data_table_versions_table_number"),
    )


class DataTableRow(Base):
    """One row: its values by column key. A column with no value has no key."""
    __tablename__ = "data_table_rows"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(nullable=False)
    table_id: Mapped[int] = mapped_column(nullable=False)
    data: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))
    updated_by: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        # with the organisation, so a row can't be in another one than its table
        ForeignKeyConstraint(
            ["table_id", "organisation_id"], ["data_tables.id", "data_tables.organisation_id"],
            ondelete="CASCADE", name="fk_data_table_rows_table",
        ),
        Index("ix_data_table_rows_table", "table_id", "id"),
    )
