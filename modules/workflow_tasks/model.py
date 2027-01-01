from datetime import datetime
from typing import Optional

from sqlalchemy import (
    BigInteger, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, Integer, String, Text,
    UniqueConstraint, func, text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from db import Base
from modules.delegations.model import TaskDelegation


class WorkflowTask(Base):
    """What one person, or anyone with a role in a unit, is asked to do in a
    running workflow (E3.5). The engine makes them (workflows/approvals.py); a
    request changes one with its instance locked."""
    __tablename__ = "workflow_tasks"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False)
    # of the same organisation: see the foreign key below
    instance_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    node_id: Mapped[str] = mapped_column(String(40), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False, server_default="")  # the node's name
    # each time the workflow asks is a round of its own: the number of the step that asked
    round: Mapped[int] = mapped_column(Integer, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)  # the order, when they take turns
    # approval: approve or reject. task: mark as done. revision: the
    # requester changes a rejected response and sends it again. form: fill in
    # another form (E4.1)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    # pending: its turn hasn't come. open. done: see outcome. cancelled: it was
    # settled without this one, or the workflow stopped
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open", server_default="open")

    # whose it is. None with a role: anyone who holds it in the unit may take
    # it. None without: nobody's (they were deleted), until it is reassigned
    assignee_id: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))
    role_id: Mapped[Optional[int]] = mapped_column(ForeignKey("roles.id", ondelete="SET NULL"))
    unit_id: Mapped[Optional[int]] = mapped_column(ForeignKey("units.id", ondelete="SET NULL"))
    # while somebody else has it for them (E4.2): whose it is, and by which
    # delegation. Kept once it is decided; cleared when it goes back or is given on
    delegated_from_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL", name="fk_workflow_tasks_delegated_from"),
    )
    delegation_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("task_delegations.id", ondelete="SET NULL", name="fk_workflow_tasks_delegation"),
    )
    # why it is theirs (T3.5.5): {"rule", "kind", "path", ..., "route", "reassigned",
    # "escalated" (while it is with the head its deadline gave it to),
    # "delegation_gone" (repository.DELEGATION_GONE)},
    # ids and codes only
    trace: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))

    outcome: Mapped[Optional[str]] = mapped_column(String(16))
    comment: Mapped[Optional[str]] = mapped_column(Text)
    decided_by: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # the caller's own key for the decision: the same request again changes nothing
    decision_key: Mapped[Optional[str]] = mapped_column(String(64))
    # a form: the response its person is writing, or sent. Another one than the
    # instance is about
    answer_submission_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("submissions.id", ondelete="SET NULL", name="fk_workflow_tasks_answer_submission"), index=True,
    )

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    opened_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    claimed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    # its deadline (E3.6), set when it opens; None: it has none. `timer_at` is
    # when the deadline job (workflows/deadlines.py) must look at it next: the
    # reminder, then the deadline, then never
    due_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    timer_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    reminded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    overdue_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # since when its clock stands still (E4.2): the job leaves it alone until
    # somebody resumes it, which moves due_at and timer_at on
    paused_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    # loaded with the task, so that a list asks no more: whether it still
    # holds decides who has the task (service._is_over)
    delegation: Mapped[Optional[TaskDelegation]] = relationship(viewonly=True, lazy="joined")

    __table_args__ = (
        # a step run twice can't ask twice
        UniqueConstraint("instance_id", "round", "position", name="uq_workflow_tasks_instance_round_position"),
        ForeignKeyConstraint(
            ["instance_id", "organisation_id"], ["workflow_instances.id", "workflow_instances.organisation_id"],
            ondelete="CASCADE", name="fk_workflow_tasks_instance",
        ),
        CheckConstraint("kind IN ('approval', 'task', 'revision', 'form')", name="ck_workflow_tasks_kind"),
        CheckConstraint("status IN ('pending', 'open', 'done', 'cancelled')", name="ck_workflow_tasks_status"),
        CheckConstraint(
            "outcome IS NULL OR outcome IN ('approved', 'rejected', 'done', 'resubmitted')",
            name="ck_workflow_tasks_outcome",
        ),
        # the inbox: mine, my role's in my unit, and what I decided
        Index("ix_workflow_tasks_assignee", "assignee_id", "status"),
        Index("ix_workflow_tasks_pool", "role_id", "unit_id", "status"),
        Index("ix_workflow_tasks_decided_by", "decided_by"),
        Index("ix_workflow_tasks_unit_id", "unit_id"),
        Index("ix_workflow_tasks_organisation_status", "organisation_id", "status"),
        # the deadline job's queue
        Index("ix_workflow_tasks_timer", "timer_at", "id",
              postgresql_where=text("status = 'open' AND timer_at IS NOT NULL")),
        # those that may have to go back (workflows/returns.py), and the two foreign keys
        Index("ix_workflow_tasks_delegated_open", "delegation_id", "id",
              postgresql_where=text("status = 'open' AND delegated_from_id IS NOT NULL")),
        Index("ix_workflow_tasks_delegation", "delegation_id", postgresql_where=text("delegation_id IS NOT NULL")),
        Index("ix_workflow_tasks_delegated_from", "delegated_from_id",
              postgresql_where=text("delegated_from_id IS NOT NULL")),
    )
