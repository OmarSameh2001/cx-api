from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.errors import AppError
from db import system_session
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.auth.service import hash_password
from modules.roles.service import ensure_role_in_organisation, holds_all, is_org_admin, permission_keys
from modules.units import repository as units_repository

from . import repository
from .dto import EmployeeCreate, EmployeeUpdate
from .model import Employee


def ensure_manager_allowed(
    db: Session, manager_id: int, organisation_id: int, employee_id: Optional[int] = None
) -> None:
    """The manager is an employee of the organisation, and not the employee
    themselves or anyone who reports to them (directly or further down):
    reporting lines can't go round in a loop."""
    manager = repository.get_employee(db, manager_id)
    if manager is None or manager.organisation_id != organisation_id:
        raise AppError(404, "employees.manager_not_found")
    if employee_id is None:
        return
    if manager_id == employee_id:
        raise AppError(400, "employees.own_manager")
    if employee_id in repository.management_chain_ids(db, manager_id, organisation_id):
        raise AppError(400, "employees.manager_loop")


def _ensure_links_in_organisation(
    db: Session, data: dict, organisation_id: int, employee_id: Optional[int] = None
) -> None:
    """Ids from the client that point at other rows must be the caller's
    organisation's: the manager, and any extra assigned units."""
    if data.get("manager_id") is not None:
        ensure_manager_allowed(db, data["manager_id"], organisation_id, employee_id)
    wanted = list(dict.fromkeys(data.get("assigned_units") or []))
    found = units_repository.unit_ids_in_organisation(db, wanted, organisation_id)
    for unit_id in wanted:  # the first missing one, in the order sent
        if unit_id not in found:
            raise AppError(404, "units.id_not_found", unit_id=unit_id)


def _ensure_employee(
    db: Session, employee_id: int, organisation_id: int, assigned_unit_ids: list[int]
) -> Employee:
    employee = repository.get_employee(db, employee_id)
    if (
        employee is None
        or employee.organisation_id != organisation_id
        or employee.unit_id not in assigned_unit_ids
    ):
        raise AppError(404, "employees.not_found")
    return employee


def list_employees(
    db: Session,
    *,
    organisation_id: int,
    assigned_unit_ids: list[int],
    limit: int,
    offset: int,
    whole_organisation: bool = False,
) -> tuple[list[Employee], int]:
    # no unit means no units, not every unit; an admin without a unit is
    # the one who sees the whole organisation
    unit_ids = None if whole_organisation and not assigned_unit_ids else list(assigned_unit_ids or [])
    items = repository.list_employees(
        db,
        organisation_id=organisation_id,
        unit_ids=unit_ids,
        limit=limit,
        offset=offset,
    )
    total = repository.count_employees(
        db,
        organisation_id=organisation_id,
        unit_ids=unit_ids,
    )
    return items, total


def get_employee(
    db: Session, employee_id: int, organisation_id: int, assigned_unit_ids: list[int]
) -> Employee:
    return _ensure_employee(db, employee_id, organisation_id, assigned_unit_ids)


def _is_org_admin(actor: EmployeePrincipal) -> bool:
    return is_org_admin(actor)


def _ensure_may_grant_role(db: Session, role_id: int, actor: EmployeePrincipal) -> None:
    """The admin role makes its holder the organisation admin, so only an
    admin may give it. Anyone else gives only a role that holds nothing they
    don't hold themselves."""
    role = ensure_role_in_organisation(db, role_id, actor.organisation_id)
    if _is_org_admin(actor):
        return
    if role.is_system:
        raise AppError(403, "employees.admin_role_admin_only")
    if not holds_all(actor, permission_keys(role)):
        raise AppError(403, "employees.role_stronger")


def _ensure_may_edit(db: Session, employee: Employee, actor: EmployeePrincipal) -> None:
    """Only an admin edits or removes an admin's account, and anyone else
    only accounts whose role holds nothing they don't: whoever can change an
    email could then sign in to that account with Google or Microsoft."""
    if _is_org_admin(actor) or employee.role_id is None:
        return
    role = ensure_role_in_organisation(db, employee.role_id, actor.organisation_id)
    if role.is_system:
        raise AppError(403, "employees.admin_admin_only")
    if not holds_all(actor, permission_keys(role)):
        raise AppError(403, "employees.stronger_account")


def employee_for_edit(db: Session, employee_id: int, actor: EmployeePrincipal) -> Employee:
    """The employee, if the actor may edit that account: in their organisation
    and units (else 404) and not an account stronger than theirs (else 403).
    For other modules that act on someone's account (sending a reset link)."""
    employee = _ensure_employee(db, employee_id, actor.organisation_id, actor.assigned_unit_ids)
    _ensure_may_edit(db, employee, actor)
    return employee


def _email_in_use(email: str, *, except_id: Optional[int] = None) -> bool:
    """Emails are unique across organisations, so this looks at them all. It
    says only yes or no: whose it is stays here."""
    with system_session() as db:
        found = repository.get_employee_by_email(db, email)
        return found is not None and found.id != except_id


def _username_in_use(username: str, *, except_id: Optional[int] = None) -> bool:
    """The same for usernames."""
    with system_session() as db:
        found = repository.get_employee_by_username(db, username)
        return found is not None and found.id != except_id


def create_employee(
    db: Session, *, payload: EmployeeCreate, actor: EmployeePrincipal
) -> Employee:
    organisation_id, assigned_unit_ids = actor.organisation_id, actor.assigned_unit_ids
    if payload.unit_id not in assigned_unit_ids:
        raise AppError(403, "employees.unit_not_assigned")
    if _email_in_use(str(payload.email)):
        raise AppError(409, "employees.email_in_use")
    if _username_in_use(payload.username):
        raise AppError(409, "employees.username_in_use")
    if payload.external_id and repository.get_employee_by_external_id(
        db, payload.external_id, organisation_id
    ) is not None:
        raise AppError(409, "employees.external_id_in_use")
    if payload.role_id is not None:
        _ensure_may_grant_role(db, payload.role_id, actor)
    _ensure_links_in_organisation(db, payload.model_dump(), organisation_id)

    employee = repository.create_employee(
        db,
        first_name=payload.first_name,
        last_name=payload.last_name,
        username=payload.username,
        email=str(payload.email),
        password_hash=hash_password(payload.password),
        organisation_id=organisation_id,
        is_active=payload.is_active,
        external_id=payload.external_id,
        phone=payload.phone,
        dob=payload.dob,
        gender=payload.gender,
        manager_id=payload.manager_id,
        unit_id=payload.unit_id,
        role_id=payload.role_id,
        assigned_units=payload.assigned_units,
    )
    audit.record_created(db, employee)
    db.commit()
    return repository.get_employee(db, employee.id)


def update_employee(
    db: Session,
    *,
    employee_id: int,
    payload: EmployeeUpdate,
    actor: EmployeePrincipal,
) -> Employee:
    organisation_id, assigned_unit_ids = actor.organisation_id, actor.assigned_unit_ids
    employee = _ensure_employee(db, employee_id, organisation_id, assigned_unit_ids)
    data = payload.model_dump(exclude_unset=True)
    if not data:
        return employee
    _ensure_may_edit(db, employee, actor)
    if "role_id" in data and data["role_id"] != employee.role_id:
        if employee.id == actor.id:
            raise AppError(403, "employees.own_role")
    if "email" in data:
        data["email"] = str(data["email"])
        if _email_in_use(data["email"], except_id=employee_id):
            raise AppError(409, "employees.email_in_use")
    if "username" in data:
        if _username_in_use(data["username"], except_id=employee_id):
            raise AppError(409, "employees.username_in_use")
    if "external_id" in data and data["external_id"]:
        existing = repository.get_employee_by_external_id(db, data["external_id"], organisation_id)
        if existing is not None and existing.id != employee_id:
            raise AppError(409, "employees.external_id_in_use")
    if "unit_id" in data and data["unit_id"] not in assigned_unit_ids:
        raise AppError(403, "employees.unit_not_assigned")
    if data.get("role_id") is not None and data["role_id"] != employee.role_id:
        _ensure_may_grant_role(db, data["role_id"], actor)
    _ensure_links_in_organisation(db, data, organisation_id, employee_id=employee.id)
    before = audit.snapshot(employee)
    repository.update_employee(db, employee, data=data)
    audit.record_changes(db, employee, before)
    db.commit()
    return repository.get_employee(db, employee_id)


def open_tasks(db: Session, *, employee_id: int, actor: EmployeePrincipal) -> int:
    """How many unfinished workflow tasks wait for this employee alone, for
    whoever may edit the account."""
    return repository.count_open_tasks(db, employee_for_edit(db, employee_id, actor))


def delete_employee(db: Session, *, employee_id: int, actor: EmployeePrincipal) -> None:
    employee = _ensure_employee(db, employee_id, actor.organisation_id, actor.assigned_unit_ids)
    _ensure_may_edit(db, employee, actor)
    # rolled back with the delete if the employee is still in use
    audit.record_deleted(db, employee)
    repository.delete_employee(db, employee)
    try:
        db.commit()
    except IntegrityError:
        # responses, assignments, forms they made or role changes still point at them
        db.rollback()
        raise AppError(409, "employees.in_use")


def direct_reports(
    db: Session, employee_id: int, organisation_id: int, assigned_unit_ids: list[int]
) -> list[Employee]:
    """The people whose manager the employee is (T2.5.3)."""
    _ensure_employee(db, employee_id, organisation_id, assigned_unit_ids)
    return repository.direct_reports(db, employee_id, organisation_id)


def management_chain(
    db: Session, employee_id: int, organisation_id: int, assigned_unit_ids: Optional[list[int]] = None
) -> list[Employee]:
    """The employee's manager, theirs and so on up, nearest first (T2.5.3).
    With assigned_unit_ids the caller must be able to see the employee;
    without, it's for the app itself (approvals, escalations)."""
    if assigned_unit_ids is not None:
        _ensure_employee(db, employee_id, organisation_id, assigned_unit_ids)
    ids = repository.management_chain_ids(db, employee_id, organisation_id)
    return repository.get_employees_in_organisation(db, ids, organisation_id)
