from datetime import datetime, time

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Time, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from db import Base


class BusinessCalendar(Base):
    """When an organisation works (E3.6): deadlines count its working hours
    and leave rules its working days. One per organisation; without a row the
    defaults of service.py hold."""
    __tablename__ = "business_calendars"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)  # an IANA name: Africa/Cairo
    # ISO weekdays, 1 Monday to 7 Sunday
    weekend_days: Mapped[list] = mapped_column(JSONB, nullable=False)
    # the same hours every working day, in that timezone
    work_start: Mapped[time] = mapped_column(Time, nullable=False)
    work_end: Mapped[time] = mapped_column(Time, nullable=False)
    # [{"date": "2027-01-07", "name": "Coptic Christmas"}], in order, a date once
    holidays: Mapped[list] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("organisation_id", name="uq_business_calendars_organisation"),
        CheckConstraint("work_start < work_end", name="ck_business_calendars_hours"),
    )
