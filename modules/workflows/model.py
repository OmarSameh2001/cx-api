from datetime import datetime
from typing import Optional

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from db import Base


class Workflow(Base):
    """A workflow (E3.3): its draft, and which published version runs."""
    __tablename__ = "workflows"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    # draft: never published. live: its triggers start instances. retired:
    # they don't, and what already runs goes on
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft", server_default="draft")
    # a WorkflowDocument (document.py), which may still be unfinished
    draft: Mapped[dict] = mapped_column(JSONB, nullable=False)
    current_version_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("workflow_versions.id", ondelete="SET NULL", use_alter=True,
                   name="fk_workflows_current_version_id"),
    )
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    # post_update: workflows and workflow_versions point at each other
    current_version: Mapped[Optional["WorkflowVersion"]] = relationship(
        foreign_keys=[current_version_id], post_update=True,
    )

    __table_args__ = (
        CheckConstraint("status IN ('draft', 'live', 'retired')", name="ck_workflows_status"),
        # the live ones of an organisation are looked up on every submission
        Index("ix_workflows_organisation_status", "organisation_id", "status"),
    )


class WorkflowVersion(Base):
    """A workflow as published. Never changed or deleted: instances stay on
    the version they started with. Its organisation is its workflow's."""
    __tablename__ = "workflow_versions"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    # the unique constraint below is also the index for this column
    workflow_id: Mapped[int] = mapped_column(ForeignKey("workflows.id", ondelete="CASCADE"), nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    document: Mapped[dict] = mapped_column(JSONB, nullable=False)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    published_by: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))

    __table_args__ = (UniqueConstraint("workflow_id", "number", name="uq_workflow_versions_workflow_number"),)
