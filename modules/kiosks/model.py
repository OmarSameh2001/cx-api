from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from db import Base


class Kiosk(Base):
    """A tablet at a branch that takes responses to one form from whoever
    walks up (T2.10.18). It is paired once with a short code and from then on
    sends its own secret token; only hashes of both are kept."""
    __tablename__ = "kiosks"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organisation_id: Mapped[int] = mapped_column(
        ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    form_id: Mapped[int] = mapped_column(ForeignKey("forms.id", ondelete="CASCADE"), nullable=False, index=True)
    # the branch every response from it is about
    unit_id: Mapped[int] = mapped_column(ForeignKey("units.id", ondelete="CASCADE"), nullable=False, index=True)
    # seconds the thank-you page shows before it starts again, and of no
    # touches before a half-answered form is cleared
    reset_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=8, server_default="8")
    idle_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=90, server_default="90")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    # sha256 of the pairing code while one is open
    pairing_code_hash: Mapped[Optional[str]] = mapped_column(String(64), unique=True)
    pairing_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # sha256 of the paired device's token; pairing again replaces it
    token_hash: Mapped[Optional[str]] = mapped_column(String(64), unique=True)
    paired_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("employees.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    form: Mapped["Form"] = relationship(foreign_keys=[form_id])  # noqa: F821
    unit: Mapped["Unit"] = relationship(foreign_keys=[unit_id])  # noqa: F821
