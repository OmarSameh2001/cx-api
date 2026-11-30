from datetime import datetime
from typing import TYPE_CHECKING, Optional

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from db import Base

if TYPE_CHECKING:
    from ..customers.model import Customer
    from ..employees.model import Employee
    from ..forms.model import Form, FormVersion
    from ..units.model import Unit


SubmissionStatus = ("in_progress", "submitted", "late", "expired")


class Submission(Base):
    __tablename__ = "submissions"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    answers: Mapped[Optional[dict]] = mapped_column(JSON)

    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="in_progress", server_default="in_progress"
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    attempt_number: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    results_revealed: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )

    score: Mapped[Optional[float]] = mapped_column(Float)
    # how `score` was reached (E1.6): {"total", "sections": [{"id", "score",
    # "weight"}], "questions": [{"field_id", "key", "score", "max"}]}, scores
    # 0-100 and question points. Set on submit and on regrade.
    scores: Mapped[Optional[dict]] = mapped_column(JSONB)
    # what graders entered by hand (E2.4): {"questions": {field_id: {"points",
    # "comment", "by", "at"}}, "override": {"score", "reason", "by", "at"}}.
    # Input to grading, so a regrade keeps it.
    grading: Mapped[Optional[dict]] = mapped_column(JSONB)

    # Public submissions: the contact details exactly as given this time
    # ({email, first_name, last_name, phone}). The customer record keeps the
    # details from first contact and is never overwritten by a submission.
    contact: Mapped[Optional[dict]] = mapped_column(JSON)

    # E2.2. On an anonymous form, who answered is not stored: user_id and
    # customer_id stay empty and this keyed hash (per form, see
    # forms.behaviour.respondent_key) lets the same person find their draft
    # and be held to one response.
    respondent_key: Mapped[Optional[str]] = mapped_column(String(64))
    # values from a signed prefilled link: {key: value}; the respondent can't change them
    hidden_fields: Mapped[Optional[dict]] = mapped_column(JSONB)
    # the shuffled order this attempt was shown: {"seed", "fields": [ids],
    # "options": {field_id: [options]}}
    question_order: Mapped[Optional[dict]] = mapped_column(JSONB)
    # the respondent last changed this response after submitting it
    edited_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    customer_id: Mapped[Optional[int]] = mapped_column(ForeignKey("customers.id"), index=True)
    # who and where the response is about (T2.5.1): from a signed prefilled
    # link, or picked by a signed-in respondent. Results count it under
    # subject_unit_id when set (see submissions.service.counted_unit).
    subject_employee_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), index=True
    )
    subject_unit_id: Mapped[Optional[int]] = mapped_column(ForeignKey("units.id"), index=True)
    # "link" (a signed link set it; fixed) or "picked" (the respondent chose
    # it and may change it while drafting)
    subject_source: Mapped[Optional[str]] = mapped_column(String(8))
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id"), index=True)
    form_id: Mapped[int] = mapped_column(ForeignKey("forms.id"), nullable=False, index=True)
    # the published version answered; answers are checked, scored and shown
    # against its questions, whatever the form looks like now
    form_version_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("form_versions.id"), index=True
    )

    customer: Mapped[Optional["Customer"]] = relationship(back_populates="submissions")
    employee: Mapped[Optional["Employee"]] = relationship(
        back_populates="submissions", foreign_keys=[user_id]
    )
    subject_employee: Mapped[Optional["Employee"]] = relationship(foreign_keys=[subject_employee_id])
    subject_unit: Mapped[Optional["Unit"]] = relationship(foreign_keys=[subject_unit_id])
    form: Mapped["Form"] = relationship(back_populates="submissions")
    form_version: Mapped[Optional["FormVersion"]] = relationship(foreign_keys=[form_version_id])

    __table_args__ = (
        Index("ix_submissions_form_user_status", "form_id", "user_id", "status"),
        Index("ix_submissions_form_customer_status", "form_id", "customer_id", "status"),
        Index(
            "ix_submissions_form_respondent_key", "form_id", "respondent_key",
            postgresql_where=text("respondent_key IS NOT NULL"),
        ),
        # the background expiry sweep (every minute)
        Index(
            "ix_submissions_open_expires_at",
            "expires_at",
            postgresql_where=text("status = 'in_progress'"),
        ),
        Index(
            "uq_submissions_one_open_user",
            "form_id",
            "user_id",
            unique=True,
            postgresql_where=text("status = 'in_progress' AND user_id IS NOT NULL"),
        ),
        Index(
            "uq_submissions_one_open_customer",
            "form_id",
            "customer_id",
            unique=True,
            postgresql_where=text("status = 'in_progress' AND customer_id IS NOT NULL"),
        ),
    )
