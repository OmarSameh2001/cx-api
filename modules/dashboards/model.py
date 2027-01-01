from datetime import datetime
from typing import Optional

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from db import Base


class DataSource(Base):
    """What a source's charts were built on (T3.8.1): its fields when a
    dashboard or saved query using it was last saved. Never written by a read."""
    __tablename__ = "data_sources"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="form", server_default="form")
    # a form, or the key of another source: "table:4" (others.key_of)
    form_id: Mapped[Optional[int]] = mapped_column(ForeignKey("forms.id", ondelete="CASCADE"))
    source_key: Mapped[Optional[str]] = mapped_column(String(40))
    # {"form_version_id", "fields": [{"key", "type", "label"}]}
    snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    refreshed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint("organisation_id", "form_id", name="uq_data_sources_organisation_form"),
        UniqueConstraint("organisation_id", "source_key", name="uq_data_sources_organisation_key"),
        CheckConstraint("(form_id IS NULL) <> (source_key IS NULL)", name="ck_data_sources_one_source"),
    )


class Dashboard(Base):
    """A page of charts (T3.8.7). Its widgets live in the document."""
    __tablename__ = "dashboards"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(String(500))
    # a Dashboard document, dashboard/1.0 (modules/schemas/dto.py)
    definition: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # the forms its widgets read, worked out on every save
    form_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer), nullable=False)
    # and the keys of its other sources
    source_keys: Mapped[list[str]] = mapped_column(
        ARRAY(String(40)), nullable=False, default=list, server_default=text("'{}'"),
    )
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("id", "organisation_id", name="uq_dashboards_id_organisation"),
        Index("ix_dashboards_organisation_id", "organisation_id"),
    )


class SavedQuery(Base):
    """A chart kept to start others from (T3.8.8)."""
    __tablename__ = "saved_queries"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    # a form, or another source's key
    form_id: Mapped[Optional[int]] = mapped_column(ForeignKey("forms.id", ondelete="CASCADE"))
    source_key: Mapped[Optional[str]] = mapped_column(String(40))
    # a Chart document, chart/1.0: the chart type is kept with its query
    definition: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_saved_queries_organisation_form", "organisation_id", "form_id"),
        CheckConstraint("(form_id IS NULL) <> (source_key IS NULL)", name="ck_saved_queries_one_source"),
    )
