from datetime import datetime
from typing import Optional

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, Integer, String, Text,
    UniqueConstraint, func, text,
)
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
        # what an instance's foreign key points at
        UniqueConstraint("id", "organisation_id", name="uq_workflows_id_organisation"),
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

    __table_args__ = (
        UniqueConstraint("workflow_id", "number", name="uq_workflow_versions_workflow_number"),
        # what an instance's foreign key points at
        UniqueConstraint("id", "workflow_id", name="uq_workflow_versions_id_workflow"),
    )


class WorkflowInstance(Base):
    """One run of a published version, for one response (E3.4). The engine
    (engine.py) moves it from node to node. A sub_workflow node starts another
    one, its child, for the same response (E4.1)."""
    __tablename__ = "workflow_instances"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False)
    # of the same organisation, and the version of this workflow: see the foreign keys below
    workflow_id: Mapped[int] = mapped_column(nullable=False)
    # stays the same when a newer version is published
    version_id: Mapped[int] = mapped_column(nullable=False, index=True)
    # the instance holds answers (fields), so it goes with the response. One
    # that another workflow started has its parent's, and so do its requester and unit
    submission_id: Mapped[Optional[int]] = mapped_column(ForeignKey("submissions.id", ondelete="CASCADE"), index=True)
    # None when nobody may be told who sent it (context.is_anonymous)
    requester_id: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"), index=True)
    # the unit it counts for, when it started
    unit_id: Mapped[Optional[int]] = mapped_column(ForeignKey("units.id", ondelete="SET NULL"), index=True)
    # the outbox event that started it, which is purged after a while
    event_id: Mapped[Optional[int]] = mapped_column(BigInteger)

    # running: its next step is due at available_at. waiting: for a person or
    # a time. completed: it reached an end node, which gives the outcome.
    # failed: stopped at error_node_id because of `error`, a code. cancelled:
    # somebody stopped it
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running", server_default="running")
    outcome: Mapped[Optional[str]] = mapped_column(String(16))
    # the node to run next, or the one it waits, ended or failed at
    current_node_id: Mapped[str] = mapped_column(String(40), nullable=False)
    # what the trigger worked out from the answers: {name: value}
    fields: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    # what people decided (E3.5): {node id: {"outcome", "by", "comment", "at"}},
    # `at` in ISO format and UTC, as JSONB keeps no order
    decisions: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    # how often each edge was taken: {edge id: times}
    passes: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))

    # the last conditions passed: [{"node", "port"}], for "why routed here"
    route: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    # the round of tasks (WorkflowTask.round) people are asked in at this
    # node; None when nobody is
    round: Mapped[Optional[int]] = mapped_column(Integer)

    # steps done so far, and how often the next one was tried
    step_number: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # when the next step may be taken. A worker that takes it moves this
    # ahead, so it is also how long the others leave the instance alone
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # when a waiting one goes on by itself (a wait node), kept until it leaves the node
    wake_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # the instance that started it, the number of the step that did, and how
    # many there are above it. See the foreign key below
    parent_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    parent_step: Mapped[Optional[int]] = mapped_column(Integer)
    depth: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    error: Mapped[Optional[str]] = mapped_column(String(64))
    error_node_id: Mapped[Optional[str]] = mapped_column(String(40))

    # the head of its history's hash chain, and when that was last checked
    # (modules/audit/chain.py)
    chain_seq: Mapped[Optional[int]] = mapped_column(Integer)
    chain_hash: Mapped[Optional[str]] = mapped_column(String(64))
    chain_checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    version: Mapped["WorkflowVersion"] = relationship()

    __table_args__ = (
        # one per workflow, not per version: a response that is submitted and
        # then graded, or an event replayed after a new version, starts no
        # second. Another workflow may run it again for the same response
        # those the nightly check takes next
        Index("ix_workflow_instances_chain_checked", "chain_checked_at", "id",
              postgresql_where=text("chain_seq IS NOT NULL")),
        Index("uq_workflow_instances_workflow_submission", "workflow_id", "submission_id", unique=True,
              postgresql_where=text("parent_id IS NULL")),
        # a step run twice starts one; also the index that finds the children
        UniqueConstraint("parent_id", "parent_step", name="uq_workflow_instances_parent_step"),
        # what a task's foreign key points at, and a child's
        UniqueConstraint("id", "organisation_id", name="uq_workflow_instances_id_organisation"),
        ForeignKeyConstraint(
            ["parent_id", "organisation_id"], ["workflow_instances.id", "workflow_instances.organisation_id"],
            ondelete="CASCADE", name="fk_workflow_instances_parent",
        ),
        ForeignKeyConstraint(
            ["workflow_id", "organisation_id"], ["workflows.id", "workflows.organisation_id"],
            ondelete="CASCADE", name="fk_workflow_instances_workflow",
        ),
        ForeignKeyConstraint(
            ["version_id", "workflow_id"], ["workflow_versions.id", "workflow_versions.workflow_id"],
            ondelete="CASCADE", name="fk_workflow_instances_version",
        ),
        CheckConstraint(
            "status IN ('running', 'waiting', 'completed', 'failed', 'cancelled')",
            name="ck_workflow_instances_status",
        ),
        # the engine's queue, and those in it that wait for a time
        Index("ix_workflow_instances_due", "available_at", "id", postgresql_where=text("status = 'running'")),
        Index("ix_workflow_instances_wake", "wake_at", "id",
              postgresql_where=text("status = 'waiting' AND wake_at IS NOT NULL")),
        Index("ix_workflow_instances_organisation_status", "organisation_id", "status"),
    )


class WorkflowTableRow(Base):
    """A row of a data table that a step of a run made, changed or found
    (E4.3). Says which row later rules read, and which one a step that runs
    again changes instead of making another."""
    __tablename__ = "workflow_table_rows"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(Integer, nullable=False)
    # the run that was there last, and its node
    instance_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    node_id: Mapped[str] = mapped_column(String(40), nullable=False)
    # the same step in every run of a family: the one no other started, and the
    # nodes down to this one, "node.node". A workflow started over starts its
    # sub-workflows anew, and those must find the rows they made before
    root_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    path: Mapped[str] = mapped_column(String(250), nullable=False)
    table_id: Mapped[int] = mapped_column(Integer, nullable=False)
    row_id: Mapped[int] = mapped_column(ForeignKey("data_table_rows.id", ondelete="CASCADE"), nullable=False)
    created: Mapped[bool] = mapped_column(Boolean, nullable=False)  # the step made the row
    step_number: Mapped[int] = mapped_column(Integer, nullable=False)
    # what rows.<node_id> reads; no longer once the run starts over or finds none
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False)

    __table_args__ = (
        UniqueConstraint("id", "organisation_id", name="uq_workflow_table_rows_id_organisation"),
        UniqueConstraint("root_id", "path", "row_id", name="uq_workflow_table_rows_step_row"),
        # a step makes one row, however often it runs
        Index("uq_workflow_table_rows_created", "root_id", "path", "table_id", unique=True,
              postgresql_where=text("created")),
        ForeignKeyConstraint(
            ["instance_id", "organisation_id"], ["workflow_instances.id", "workflow_instances.organisation_id"],
            ondelete="CASCADE", name="fk_workflow_table_rows_instance",
        ),
        ForeignKeyConstraint(
            ["table_id", "organisation_id"], ["data_tables.id", "data_tables.organisation_id"],
            ondelete="CASCADE", name="fk_workflow_table_rows_table",
        ),
        Index("ix_workflow_table_rows_instance", "instance_id"),
        Index("ix_workflow_table_rows_row", "row_id"),
        Index("ix_workflow_table_rows_table", "table_id"),
    )


class WorkflowSource(Base):
    """A response whose answers are in something a workflow keeps, so that they
    go with it when it is erased (E4.3): in a column of a row (`table_row_id`),
    or in a field that another workflow gave a run (`instance_id`)."""
    __tablename__ = "workflow_sources"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(Integer, nullable=False)
    table_row_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    instance_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    # the column or the field. None: what the row was found by, and the
    # response its run is about
    name: Mapped[Optional[str]] = mapped_column(String(40))
    # no foreign key: erasing needs it until the last moment, and a cascade
    # would take it first
    submission_id: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        CheckConstraint("(table_row_id IS NULL) <> (instance_id IS NULL)", name="ck_workflow_sources_one_place"),
        ForeignKeyConstraint(
            ["table_row_id", "organisation_id"], ["workflow_table_rows.id", "workflow_table_rows.organisation_id"],
            ondelete="CASCADE", name="fk_workflow_sources_table_row",
        ),
        ForeignKeyConstraint(
            ["instance_id", "organisation_id"], ["workflow_instances.id", "workflow_instances.organisation_id"],
            ondelete="CASCADE", name="fk_workflow_sources_instance",
        ),
        Index("ix_workflow_sources_submission", "submission_id"),
        Index("ix_workflow_sources_table_row", "table_row_id"),
        Index("ix_workflow_sources_instance", "instance_id"),
    )
