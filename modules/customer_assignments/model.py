from datetime import datetime
from typing import TYPE_CHECKING, Optional

from sqlalchemy import (
    BigInteger, CheckConstraint, DateTime, ForeignKey, Index, SmallInteger, String, UniqueConstraint, func, text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from db import Base

if TYPE_CHECKING:
    from ..customers.model import Customer
    from ..forms.model import Form


class FormCustomerAssignment(Base):
    """A form a customer is asked to answer (T2.5.7). The customer answers
    through a personal signed link, and the response is tied to them without
    asking for their details. submission_id is the first response through it."""

    __tablename__ = "form_customer_assignments"
    __table_args__ = (
        UniqueConstraint("form_id", "customer_id", name="uq_form_customer_assignments_form_customer"),
        Index("ix_form_customer_assignments_org_form", "organisation_id", "form_id"),
        Index("ix_form_customer_assignments_email_delivery_id", "email_delivery_id",
              postgresql_where=text("email_delivery_id IS NOT NULL")),
        CheckConstraint("email_status IN ('queued', 'sent', 'failed')",
                        name="ck_form_customer_assignments_email_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(
        ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False
    )
    form_id: Mapped[int] = mapped_column(ForeignKey("forms.id", ondelete="CASCADE"), nullable=False)
    customer_id: Mapped[int] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    assigned_by: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))
    assigned_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    due_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    submission_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("submissions.id", ondelete="SET NULL")
    )
    answered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    # the emailed invitation (T2.6.2): null until emailed, then queued, sent
    # or failed for the last email. The delivery row is purged after a while,
    # so how it went is kept here.
    email_status: Mapped[Optional[str]] = mapped_column(String(16))
    email_queued_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    email_sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    email_count: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default="0")
    email_delivery_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("notification_deliveries.id", ondelete="SET NULL")
    )
    # the first time the customer opened their personal link
    opened_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    customer: Mapped["Customer"] = relationship()
    form: Mapped["Form"] = relationship()
