from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.errors import AppError
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal

from . import repository
from .dto import UnitCreate, UnitUpdate
from .model import Unit


def resolve_organisation(viewer: EmployeePrincipal, requested: Optional[int]) -> int:
    """The organisation a unit request acts on. The client may name one (the
    Organisation page does), but only a platform admin may name another
    organisation than their own; anyone else gets 404, as if it didn't exist."""
    if requested is None or requested == viewer.organisation_id:
        return viewer.organisation_id
    if viewer.is_platform_admin:
        return requested
    raise AppError(404, "organisations.not_found")


def _ensure_unit(db: Session, unit_id: int, organisation_id: int) -> Unit:
    unit = repository.get_unit(db, unit_id)
    if unit is None or unit.organisation_id != organisation_id:
        raise AppError(404, "units.not_found")
    return unit


def _ensure_head_in_organisation(db: Session, head_employee_id: Optional[int], organisation_id: int) -> None:
    """A unit's head is an employee of the same organisation (any unit: a
    regional manager can head a branch below their own unit)."""
    if head_employee_id is None:
        return
    from modules.employees import repository as employees_repository

    head = employees_repository.get_employee(db, head_employee_id)
    if head is None or head.organisation_id != organisation_id:
        raise AppError(404, "units.head_not_found")


def list_units(
    db: Session, *, organisation_id: int, type: Optional[str] = None, limit: int, offset: int
) -> tuple[list[Unit], int]:
    items = repository.list_units(db, organisation_id=organisation_id, type=type, limit=limit, offset=offset)
    total = repository.count_units(db, organisation_id=organisation_id, type=type)
    return items, total


def get_unit(db: Session, unit_id: int, organisation_id: int) -> Unit:
    return _ensure_unit(db, unit_id, organisation_id)


def create_unit(db: Session, *, payload: UnitCreate, organisation_id: int) -> Unit:
    if payload.external_id:
        existing = repository.get_unit_by_external_id(db, payload.external_id, organisation_id)
        if existing:
            raise AppError(409, "units.external_id_in_use")
    if payload.parent_unit_id is not None:
        parent = repository.get_unit(db, payload.parent_unit_id)
        if parent is None or parent.organisation_id != organisation_id:
            raise AppError(400, "units.parent_not_found")
    _ensure_head_in_organisation(db, payload.head_employee_id, organisation_id)
    unit = repository.create_unit(
        db,
        name=payload.name,
        type=payload.type,
        contact_info=payload.contact_info,
        is_active=payload.is_active,
        organisation_id=organisation_id,
        parent_unit_id=payload.parent_unit_id,
        external_id=payload.external_id,
        head_employee_id=payload.head_employee_id,
        latitude=payload.latitude,
        longitude=payload.longitude,
    )
    audit.record_created(db, unit)
    db.commit()
    return repository.get_unit(db, unit.id)


def _ensure_may_move(unit: Unit, new_parent_id: Optional[int], actor: Optional[EmployeePrincipal]) -> None:
    """Who isn't an admin moves only a unit of theirs, and only under one of
    theirs: what someone sees is their unit and everything under it, so
    moving another unit under theirs would widen it."""
    if actor is None or actor.is_admin or actor.is_platform_admin:
        return
    if new_parent_id == unit.parent_unit_id:
        return
    mine = set(actor.assigned_unit_ids or [])
    if unit.id not in mine or (new_parent_id is not None and new_parent_id not in mine):
        raise AppError(403, "units.move_outside_scope")


def update_unit(
    db: Session, unit_id: int, organisation_id: int, *, payload: UnitUpdate,
    actor: Optional[EmployeePrincipal] = None,
) -> Unit:
    unit = _ensure_unit(db, unit_id, organisation_id)
    data = payload.model_dump(exclude_unset=True)
    if not data:
        return unit
    if "external_id" in data and data["external_id"]:
        existing = repository.get_unit_by_external_id(db, data["external_id"], organisation_id)
        if existing and existing.id != unit_id:
            raise AppError(409, "units.external_id_in_use")
    if data.get("head_employee_id") is not None:
        _ensure_head_in_organisation(db, data["head_employee_id"], organisation_id)
    if "parent_unit_id" in data and data["parent_unit_id"] is not None:
        parent = repository.get_unit(db, data["parent_unit_id"])
        if parent is None or parent.organisation_id != organisation_id:
            raise AppError(400, "units.parent_not_found")
        if data["parent_unit_id"] == unit_id:
            raise AppError(400, "units.own_parent")
        if data["parent_unit_id"] in repository.get_descendant_unit_ids(db, unit_id):
            raise AppError(400, "units.under_own_child")
    if "parent_unit_id" in data:
        _ensure_may_move(unit, data["parent_unit_id"], actor)
    before = audit.snapshot(unit)
    repository.update_unit(db, unit, data=data)
    audit.record_changes(db, unit, before)
    db.commit()
    return repository.get_unit(db, unit_id)


def delete_unit(db: Session, unit_id: int, organisation_id: int) -> None:
    unit = _ensure_unit(db, unit_id, organisation_id)
    # rolled back with the delete if the unit is still in use
    audit.record_deleted(db, unit)
    repository.delete_unit(db, unit)
    try:
        db.commit()
    except IntegrityError:
        # employees, assignments, child units or responses about it still point at it
        db.rollback()
        raise AppError(409, "units.in_use")
