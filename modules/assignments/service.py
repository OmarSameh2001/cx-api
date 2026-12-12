from typing import Optional

from sqlalchemy.orm import Session

from common.errors import AppError
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.employees.model import Employee
from modules.units.model import Unit

from . import repository
from .dto import AssignmentCreate, AssignmentUpdate
from .model import Assignment

# An assignment belongs to the organisation of its unit, and its employee must
# be in that organisation too. Rows of another organisation are reported as
# missing (404), so their existence does not leak. Someone who isn't an admin
# works only with their own units (their unit and those under it): another
# unit's assignment, unit or employee is missing for them too. Changes go to
# the audit log.


def _units_of(actor: EmployeePrincipal) -> Optional[set[int]]:
    """The units the actor works with; None: every unit (admins)."""
    if actor.is_admin or actor.is_platform_admin:
        return None
    units = set(actor.assigned_unit_ids or [])
    if actor.unit_id is not None:
        units.add(actor.unit_id)
    return units


def _ensure_employee_in_organisation(db: Session, employee_id: int, actor: EmployeePrincipal) -> None:
    employee = db.get(Employee, employee_id)
    units = _units_of(actor)
    if (
        employee is None
        or employee.organisation_id != actor.organisation_id
        or (units is not None and employee.unit_id not in units)
    ):
        raise AppError(404, "employees.not_found")


def _ensure_unit_in_organisation(db: Session, unit_id: int, actor: EmployeePrincipal) -> None:
    unit = db.get(Unit, unit_id)
    units = _units_of(actor)
    if unit is None or unit.organisation_id != actor.organisation_id or (units is not None and unit.id not in units):
        raise AppError(404, "units.not_found")


def get_assignment(db: Session, assignment_id: int, actor: EmployeePrincipal) -> Assignment:
    assignment = repository.get_assignment(db, assignment_id)
    units = _units_of(actor)
    if (
        assignment is None
        or assignment.unit.organisation_id != actor.organisation_id
        or (units is not None and assignment.unit_id not in units)
    ):
        raise AppError(404, "assignments.not_found")
    return assignment


def list_assignments(
    db: Session,
    *,
    actor: EmployeePrincipal,
    user_id: Optional[int],
    unit_id: Optional[int],
    assigned_by: Optional[int],
    limit: int,
    offset: int,
) -> tuple[list[Assignment], int]:
    units = _units_of(actor)
    filters = dict(
        organisation_id=actor.organisation_id,
        user_id=user_id,
        unit_id=unit_id,
        unit_ids=sorted(units) if units is not None else None,
        assigned_by=assigned_by,
    )
    items = repository.list_assignments(db, **filters, limit=limit, offset=offset)
    total = repository.count_assignments(db, **filters)
    return items, total


def create_assignment(
    db: Session, *, payload: AssignmentCreate, actor: EmployeePrincipal
) -> Assignment:
    _ensure_unit_in_organisation(db, payload.unit_id, actor)
    _ensure_employee_in_organisation(db, payload.user_id, actor)
    assignment = repository.create_assignment(
        db,
        user_id=payload.user_id,
        unit_id=payload.unit_id,
        description=payload.description,
        assigned_by=actor.id,
    )
    audit.record_created(db, assignment)
    db.commit()
    db.refresh(assignment)
    return assignment


def update_assignment(
    db: Session,
    *,
    assignment_id: int,
    payload: AssignmentUpdate,
    actor: EmployeePrincipal,
) -> Assignment:
    assignment = get_assignment(db, assignment_id, actor)
    data = payload.model_dump(exclude_unset=True)
    if "unit_id" in data:
        _ensure_unit_in_organisation(db, data["unit_id"], actor)
    if "user_id" in data:
        _ensure_employee_in_organisation(db, data["user_id"], actor)
    if not data:
        return assignment
    before = audit.snapshot(assignment)
    repository.update_assignment(db, assignment, data=data)
    audit.record_changes(db, assignment, before)
    db.commit()
    db.refresh(assignment)
    return assignment


def delete_assignment(db: Session, *, assignment_id: int, actor: EmployeePrincipal) -> None:
    assignment = get_assignment(db, assignment_id, actor)
    audit.record_deleted(db, assignment)
    repository.delete_assignment(db, assignment)
    db.commit()
