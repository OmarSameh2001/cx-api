from typing import TYPE_CHECKING, List, Optional

from sqlalchemy import Boolean, CheckConstraint, Float, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from db import Base

if TYPE_CHECKING:
    from ..assignments.model import Assignment
    from ..employees.model import Employee
    from ..organisations.model import Organisation

class Unit(Base):
    __tablename__ = "units"
    __table_args__ = (
        UniqueConstraint("organisation_id", "external_id", name="uq_units_organisation_id_external_id"),
        CheckConstraint("(latitude IS NULL) = (longitude IS NULL)", name="ck_units_whole_place"),
        CheckConstraint(
            "latitude BETWEEN -90 AND 90 AND longitude BETWEEN -180 AND 180", name="ck_units_place_on_earth",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    # unique per organisation
    external_id: Mapped[Optional[str]] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    type: Mapped[Optional[str]] = mapped_column(String(64))
    contact_info: Mapped[Optional[str]] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # where it is, for the map of branches (T4.7.3): both, or neither
    latitude: Mapped[Optional[float]] = mapped_column(Float)
    longitude: Mapped[Optional[float]] = mapped_column(Float)

    organisation_id: Mapped[int] = mapped_column(
        ForeignKey("organisations.id"), nullable=False, index=True
    )
    parent_unit_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("units.id"), index=True
    )
    # the unit's head (T2.5.2): approvals and escalations can go to them
    head_employee_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("employees.id", ondelete="SET NULL"), index=True
    )

    organisation: Mapped["Organisation"] = relationship(back_populates="units")
    parent_unit: Mapped[Optional["Unit"]] = relationship(
        remote_side="Unit.id", back_populates="child_units"
    )
    # left to the database: a unit still in use can't be deleted (units.in_use),
    # rather than its sub-units, employees and assignments being cut loose
    child_units: Mapped[List["Unit"]] = relationship(back_populates="parent_unit", passive_deletes="all")

    employees: Mapped[List["Employee"]] = relationship(
        back_populates="unit", foreign_keys="Employee.unit_id", passive_deletes="all"
    )
    head: Mapped[Optional["Employee"]] = relationship(foreign_keys=[head_employee_id])
    assignments: Mapped[List["Assignment"]] = relationship(back_populates="unit", passive_deletes="all")
