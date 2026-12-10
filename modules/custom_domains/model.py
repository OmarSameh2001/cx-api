from datetime import datetime
from typing import Optional

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from db import Base


class CustomDomain(Base):
    """An organisation's own domain for its respondent pages (T2.10.17), e.g.
    forms.acme.com. It serves cx-front once its DNS points there (verified);
    on it, only that organisation's forms open. A domain belongs to one
    organisation."""
    __tablename__ = "custom_domains"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'verified')", name="ck_custom_domains_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(
        ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # lower case, without a trailing dot; unique across organisations
    hostname: Mapped[str] = mapped_column(String(253), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending", default="pending")
    # the DNS records still to add: [{"type", "name", "value"}]
    records: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
