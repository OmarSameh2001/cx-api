from datetime import date, datetime
from typing import Optional

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Date, DateTime, ForeignKey, ForeignKeyConstraint, Index, Integer, LargeBinary,
    SmallInteger, String, UniqueConstraint, func, text,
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


def _of_dashboard(name: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["dashboard_id", "organisation_id"], ["dashboards.id", "dashboards.organisation_id"], ondelete="CASCADE",
        name=f"fk_{name}_dashboard",
    )


class DashboardLink(Base):
    """A link that opens a dashboard, only to look at, until it expires or is
    taken back (T4.9.3). The link itself is signed (links.py), not kept."""
    __tablename__ = "dashboard_links"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(Integer, nullable=False)
    dashboard_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (_of_dashboard("dashboard_links"),)


class DashboardFile(Base):
    """A PNG or PDF somebody asked for (T4.9.2): theirs alone, for an hour."""
    __tablename__ = "dashboard_files"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(Integer, nullable=False)
    dashboard_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"), nullable=False)
    format: Mapped[str] = mapped_column(String(8), nullable=False)
    # the filters, as the page's address holds them
    query: Mapped[str] = mapped_column(String(4000), nullable=False)
    locale: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    # what its owner might see when it was drawn (files.py)
    access: Mapped[Optional[str]] = mapped_column(String(24))
    content: Mapped[Optional[bytes]] = mapped_column(LargeBinary, deferred=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        _of_dashboard("dashboard_files"),
        CheckConstraint("format IN ('png', 'pdf')", name="ck_dashboard_files_format"),
        CheckConstraint("status IN ('pending', 'running', 'done', 'failed')", name="ck_dashboard_files_status"),
    )


class DashboardSchedule(Base):
    """When a dashboard is sent, and to whom (T4.9.4)."""
    __tablename__ = "dashboard_schedules"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(Integer, nullable=False)
    dashboard_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"), nullable=False)
    frequency: Mapped[str] = mapped_column(String(8), nullable=False)
    # of the week (0 is Monday) or of the month; None: every day
    day: Mapped[Optional[int]] = mapped_column(SmallInteger)
    # in the organisation's time zone
    hour: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    # which days' responses: all, or the day, week or month before
    period: Mapped[str] = mapped_column(String(8), nullable=False)
    recipient_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    next_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        _of_dashboard("dashboard_schedules"),
        CheckConstraint("frequency IN ('daily', 'weekly', 'monthly')", name="ck_dashboard_schedules_frequency"),
        CheckConstraint("period IN ('all', 'day', 'week', 'month')", name="ck_dashboard_schedules_period"),
        CheckConstraint("hour BETWEEN 0 AND 23", name="ck_dashboard_schedules_hour"),
        CheckConstraint(
            "CASE frequency WHEN 'daily' THEN day IS NULL WHEN 'weekly' THEN day IS NOT NULL AND day BETWEEN 0 AND 6 "
            "ELSE day IS NOT NULL AND day BETWEEN 1 AND 28 END",
            name="ck_dashboard_schedules_day",
        ),
        # the job's queue, each organisation in turn (common/turns.py)
        Index("ix_dashboard_schedules_due", "organisation_id", "next_run_at", "id", postgresql_where=text("is_active")),
    )


class DashboardSnapshot(Base):
    """A dashboard as one person saw it at a moment (T4.9.4): theirs alone.
    Holds rows with ids, never names (snapshots.py)."""
    __tablename__ = "dashboard_snapshots"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(Integer, nullable=False)
    dashboard_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    schedule_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("dashboard_schedules.id", ondelete="SET NULL"), index=True,
    )
    recipient_id: Mapped[int] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_from: Mapped[Optional[date]] = mapped_column(Date)
    period_to: Mapped[Optional[date]] = mapped_column(Date)
    definition: Mapped[Optional[dict]] = mapped_column(JSONB)
    # by widget: {"rows", "truncated", "state"}, or null for one that couldn't be worked out
    answers: Mapped[Optional[dict]] = mapped_column(JSONB)
    taken_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        _of_dashboard("dashboard_snapshots"),
        CheckConstraint("status IN ('pending', 'done', 'skipped', 'failed')", name="ck_dashboard_snapshots_status"),
        Index("ix_dashboard_snapshots_due", "organisation_id", "next_attempt_at", "id",
              postgresql_where=text("status = 'pending'")),
    )
