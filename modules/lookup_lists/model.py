from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, Index, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from db import Base


class LookupList(Base):
    """An organisation's own list of answers for picker questions (T2.10.10):
    product lines, departments, regions... Each item is a code (stored with
    the answer, so it never changes once answers use it) and its English and
    Arabic labels."""
    __tablename__ = "lookup_lists"
    # one name per organisation, whatever its case (migration e6f7a8b9c0d1)
    __table_args__ = (
        Index("uq_lookup_lists_organisation_lower_name", "organisation_id", func.lower(text("name")), unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(
        ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    # [{"code": "...", "en": "...", "ar": "..."}], in the order shown
    items: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
