from datetime import date
from typing import TYPE_CHECKING, List, Optional

from sqlalchemy import ARRAY, Boolean, Date, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from db import Base

if TYPE_CHECKING:
    from ..assignments.model import Assignment
    from ..organisations.model import Organisation
    from ..roles.model import Role
    from ..submissions.model import Submission
    from ..units.model import Unit

class Employee(Base):
    __tablename__ = "employees"
    __table_args__ = (
        UniqueConstraint(
            "organisation_id", "external_id", name="uq_employees_organisation_id_external_id"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    # unique per organisation
    external_id: Mapped[Optional[str]] = mapped_column(String(64))
    first_name: Mapped[str] = mapped_column(String(120), nullable=False)
    last_name: Mapped[str] = mapped_column(String(120), nullable=False)
    username: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    password: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Runs the platform (organisations, tenants, the permission catalogue).
    # Deliberately not a role permission, so no organisation role can grant it.
    is_platform_admin: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    email_code: Mapped[Optional[str]] = mapped_column(String(16))
    phone: Mapped[Optional[str]] = mapped_column(String(32))
    dob: Mapped[Optional[date]] = mapped_column("DOB", Date)
    gender: Mapped[Optional[str]] = mapped_column(String(16))
    profile_picture: Mapped[Optional[str]] = mapped_column(String(512))
    # the language the person chose (en, ar...); emails and notifications use it
    preferred_locale: Mapped[Optional[str]] = mapped_column(String(8))
    refresh_tokens: Mapped[list[str]] = mapped_column(
        ARRAY(String(64)), nullable=False, server_default="{}", default=list
    )
    assigned_units: Mapped[list[int]] = mapped_column(
        ARRAY(Integer), nullable=False, server_default="{}", default=list
    )

    manager_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), index=True
    )
    unit_id: Mapped[Optional[int]] = mapped_column(ForeignKey("units.id"), index=True)
    organisation_id: Mapped[int] = mapped_column(
        ForeignKey("organisations.id"), nullable=False, index=True
    )
    role_id: Mapped[Optional[int]] = mapped_column(ForeignKey("roles.id"), index=True)

    manager: Mapped[Optional["Employee"]] = relationship(
        remote_side="Employee.id", back_populates="reports"
    )
    reports: Mapped[List["Employee"]] = relationship(back_populates="manager")

    unit: Mapped[Optional["Unit"]] = relationship(back_populates="employees", foreign_keys=[unit_id])
    organisation: Mapped["Organisation"] = relationship(back_populates="employees")
    role: Mapped[Optional["Role"]] = relationship(back_populates="employees")

    # left to the database: deleting an employee with responses is refused
    # there (employees.in_use), never done by clearing who answered
    submissions: Mapped[List["Submission"]] = relationship(
        back_populates="employee", foreign_keys="Submission.user_id", passive_deletes="all"
    )
    assignments: Mapped[List["Assignment"]] = relationship(
        back_populates="employee", foreign_keys="Assignment.user_id"
    )
