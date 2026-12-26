from datetime import date
from typing import TYPE_CHECKING, Any, List, Optional

from sqlalchemy import CheckConstraint, Date, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from db import Base

if TYPE_CHECKING:
    from ..customers.model import Customer
    from ..employees.model import Employee
    from ..roles.model import Role
    from ..subscriptions.model import SubscriptionPlan
    from ..tenants.model import Tenant
    from ..units.model import Unit

class Organisation(Base):
    __tablename__ = "organisations"
    __table_args__ = (
        CheckConstraint(
            "retention_days IS NULL OR (retention_days >= 30 AND retention_days <= 36500)",
            name="ck_organisations_retention_days",
        ),
        CheckConstraint("retention_action IN ('delete', 'anonymise')", name="ck_organisations_retention_action"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    external_id: Mapped[Optional[str]] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # an external image URL (older organisations); logo_file_id wins when set
    logo: Mapped[Optional[str]] = mapped_column(String(512))
    logo_file_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("files.id", ondelete="SET NULL", use_alter=True, name="fk_organisations_logo_file_id")
    )
    industry: Mapped[Optional[str]] = mapped_column(String(120))
    contact_info: Mapped[Optional[str]] = mapped_column(Text)
    subscription_end: Mapped[Optional[date]] = mapped_column(Date)
    # the colours respondent pages take (T2.10.16), see dto.OrganisationBranding;
    # a form's own theme wins over them
    branding: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default="{}", default=dict
    )
    # who may sign in with Google, Microsoft...; see modules/sso/dto.SignInSettings
    sign_in_settings: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default="{}", default=dict
    )

    # data retention (T2.10.24): responses older than this many days are
    # deleted or anonymised by the daily job; null keeps them for ever
    retention_days: Mapped[Optional[int]] = mapped_column(Integer)
    retention_action: Mapped[str] = mapped_column(
        String(16), nullable=False, default="anonymise", server_default="anonymise"
    )

    # the organisation's own Slack incoming webhook, encrypted and sealed to
    # this organisation (modules/slack); never returned by any endpoint
    slack_webhook_encrypted: Mapped[Optional[str]] = mapped_column(Text)
    slack_webhook_hint: Mapped[Optional[str]] = mapped_column(String(8))
    # the same for Microsoft Teams (modules/teams)
    teams_webhook_encrypted: Mapped[Optional[str]] = mapped_column(Text)
    teams_webhook_hint: Mapped[Optional[str]] = mapped_column(String(8))

    subscription_plan_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("subscription_plans.id"), index=True
    )

    subscription_plan: Mapped[Optional["SubscriptionPlan"]] = relationship(
        back_populates="organisations"
    )
    # only an empty organisation can be deleted (organisations.not_empty); the
    # ORM must not cut these loose first
    tenant: Mapped[Optional["Tenant"]] = relationship(
        back_populates="organisation", uselist=False, passive_deletes="all"
    )
    units: Mapped[List["Unit"]] = relationship(back_populates="organisation", passive_deletes="all")
    employees: Mapped[List["Employee"]] = relationship(
        back_populates="organisation", passive_deletes="all"
    )
    # ORM cascade (not passive): it also removes each role's role_permissions,
    # whose FK to roles has no ON DELETE.
    roles: Mapped[List["Role"]] = relationship(
        back_populates="organisation", cascade="all, delete-orphan"
    )
    # the database cascades (ON DELETE CASCADE), the ORM must not null the FK
    customers: Mapped[List["Customer"]] = relationship(
        back_populates="organisation", passive_deletes=True
    )
