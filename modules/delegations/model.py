from datetime import datetime
from typing import Optional

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from db import Base


class TaskDelegation(Base):
    """Somebody else gets an employee's workflow tasks for a while (E4.2).
    Those that open in this time go to the delegate (workflows/approvals.py),
    and what is still open when it is over comes back (workflows/returns.py)."""
    __tablename__ = "task_delegations"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False)
    # whose tasks, and who gets them: both of the organisation (checked in the service)
    employee_id: Mapped[int] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"), nullable=False)
    delegate_id: Mapped[int] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"), nullable=False)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # when somebody ended it before its time
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # the ids of the workflows it is for; None: all of them
    workflow_ids: Mapped[Optional[list]] = mapped_column(JSONB(none_as_null=True))
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint("employee_id <> delegate_id", name="ck_task_delegations_two_people"),
        CheckConstraint("starts_at < ends_at", name="ck_task_delegations_times"),
        Index("ix_task_delegations_organisation_employee", "organisation_id", "employee_id", "ends_at"),
        Index("ix_task_delegations_employee", "employee_id"),
        Index("ix_task_delegations_delegate", "delegate_id"),
    )
