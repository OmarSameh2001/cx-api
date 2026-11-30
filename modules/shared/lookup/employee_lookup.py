from typing import Optional

from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from modules.employees.model import Employee
from modules.units.model import Unit


class EmployeeLookup(BaseModel):
    id: int
    name: str
    email: str
    unit_name: Optional[str] = None


def search_employees(
    db: Session,
    *,
    organisation_id: int,
    unit_ids: Optional[list[int]],
    search: Optional[str] = None,
    limit: int = 20,
) -> list[EmployeeLookup]:
    """Active employees of the organisation; with `unit_ids`, only those in
    these units (the caller's own unit and the units under it)."""
    stmt = (
        select(Employee, Unit.name)
        .outerjoin(Unit, Employee.unit_id == Unit.id)
        .where(Employee.organisation_id == organisation_id, Employee.is_active.is_(True))
    )
    if unit_ids is not None:
        if not unit_ids:
            return []
        stmt = stmt.where(Employee.unit_id.in_(unit_ids))
    if search:
        pattern = f"%{search}%"
        stmt = stmt.where(
            or_(
                Employee.first_name.ilike(pattern),
                Employee.last_name.ilike(pattern),
                Employee.email.ilike(pattern),
            )
        )
    rows = db.execute(stmt.order_by(Employee.first_name, Employee.last_name).limit(limit)).all()
    return [
        EmployeeLookup(
            id=r.id,
            name=f"{r.first_name} {r.last_name}",
            email=r.email.split("@")[0],
            unit_name=unit_name,
        )
        for r, unit_name in rows
    ]
