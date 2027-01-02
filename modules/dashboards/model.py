from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, Integer, String, UniqueConstraint, func,
    text,
)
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
    # who may open it, beside its maker, admins and those it is shared with
    # (T4.7.5). "private": nobody; "data": whoever sees one of its sources
    visibility: Mapped[str] = mapped_column(String(16), nullable=False, default="private", server_default="private")
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("id", "organisation_id", name="uq_dashboards_id_organisation"),
        CheckConstraint("visibility IN ('private', 'data')", name="ck_dashboards_visibility"),
        Index("ix_dashboards_organisation_id", "organisation_id"),
    )


class DashboardShare(Base):
    """One role, person or unit (with the units under it) a dashboard is
    shared with (T4.7.5). It lets them open it, never see more of its data."""
    __tablename__ = "dashboard_shares"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(Integer, nullable=False)
    dashboard_id: Mapped[int] = mapped_column(Integer, nullable=False)
    role_id: Mapped[Optional[int]] = mapped_column(ForeignKey("roles.id", ondelete="CASCADE"), index=True)
    employee_id: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"), index=True)
    unit_id: Mapped[Optional[int]] = mapped_column(ForeignKey("units.id", ondelete="CASCADE"), index=True)
    can_edit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ["dashboard_id", "organisation_id"], ["dashboards.id", "dashboards.organisation_id"],
            ondelete="CASCADE", name="fk_dashboard_shares_dashboard",
        ),
        CheckConstraint("num_nonnulls(role_id, employee_id, unit_id) = 1", name="ck_dashboard_shares_one_target"),
        UniqueConstraint("dashboard_id", "role_id", name="uq_dashboard_shares_role"),
        UniqueConstraint("dashboard_id", "employee_id", name="uq_dashboard_shares_employee"),
        UniqueConstraint("dashboard_id", "unit_id", name="uq_dashboard_shares_unit"),
    )


class CalculatedMeasure(Base):
    """A measure worked out from others by a formula, for any chart of its source (T4.7.1)."""
    __tablename__ = "calculated_measures"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    # a form, or another source's key
    form_id: Mapped[Optional[int]] = mapped_column(ForeignKey("forms.id", ondelete="CASCADE"), index=True)
    source_key: Mapped[Optional[str]] = mapped_column(String(40))
    # a CalculatedMeasure document, measure/1.0 (modules/schemas/dto.py)
    definition: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_calculated_measures_organisation_form", "organisation_id", "form_id"),
        CheckConstraint("(form_id IS NULL) <> (source_key IS NULL)", name="ck_calculated_measures_one_source"),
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
