"""Who a workflow's people rules mean (E3.4): the line manager, a unit's head,
who holds a role in a unit, a named employee, or who sent the response.

Only active employees of the organisation are returned, by id. What finding
nobody means is the caller's to decide: a message goes to no one, while an
approval can't go on, and says why (`Found.reason`, E3.5).
"""

from dataclasses import dataclass
from typing import Any, Iterable, Optional

from sqlalchemy.orm import Session

from modules.employees import repository as employees_repository
from modules.units import repository as units_repository


@dataclass(frozen=True)
class Found:
    """Who one rule means, and how that was worked out: ids and codes only."""
    employees: list[int]
    # nobody: person_unknown (an anonymous response, a customer), no_manager,
    # no_unit, no_head, nobody_in_role, not_chosen, or inactive (deactivated or deleted)
    reason: Optional[str] = None
    # the managers passed on the way up, the one meant last
    path: tuple[int, ...] = ()
    unit_id: Optional[int] = None  # the unit whose head or role holders they are


def _candidates(db: Session, rule: Any, data: dict[str, Any], organisation_id: int) -> Found:
    if rule.kind == "employee":
        return Found([rule.employee_id]) if rule.employee_id is not None else Found([], "not_chosen")
    # {"id", "unit"} of who sent it or who it is about; null where unknown, as
    # on an anonymous response
    about = data["requester" if rule.kind == "requester" else rule.of]
    if rule.kind == "requester":
        return Found([about["id"]]) if about["id"] is not None else Found([], "person_unknown")
    if rule.kind == "manager":
        if about["id"] is None:
            return Found([], "person_unknown")
        path = tuple(employees_repository.management_chain_ids(db, about["id"], organisation_id)[:rule.levels])
        if len(path) < rule.levels:
            return Found([], "no_manager", path)
        return Found([path[-1]], None, path)

    unit_id = rule.unit_id if rule.unit_id is not None else about["unit"]
    if unit_id is None:
        return Found([], "no_unit")  # never the whole organisation instead
    if rule.kind == "unit_head":
        unit = units_repository.get_unit(db, unit_id)
        head = unit.head_employee_id if unit is not None and unit.organisation_id == organisation_id else None
        return Found([head], unit_id=unit_id) if head is not None else Found([], "no_head", unit_id=unit_id)
    if rule.kind == "role":
        if rule.role_id is None:
            return Found([], "not_chosen", unit_id=unit_id)
        holders = employees_repository.active_ids_with_role(
            db, role_id=rule.role_id, unit_id=unit_id, organisation_id=organisation_id,
        )
        return Found(holders, None if holders else "nobody_in_role", unit_id=unit_id)
    raise ValueError(f"unknown people rule {rule.kind!r}")


def find(db: Session, rule: Any, data: dict[str, Any], *, organisation_id: int) -> Found:
    """The employees one PersonRule means. `data` is what the workflow's rules
    read (context.build): its requester and subject."""
    found = _candidates(db, rule, data, organisation_id)
    if not found.employees:
        return found
    active = employees_repository.active_ids_in_organisation(db, found.employees, organisation_id)
    employees = [i for i in found.employees if i in active]
    return Found(employees, None if employees else "inactive", found.path, found.unit_id)


def resolve(db: Session, rule: Any, data: dict[str, Any], *, organisation_id: int) -> list[int]:
    return find(db, rule, data, organisation_id=organisation_id).employees


def resolve_all(
    db: Session, rules: Iterable[Any], data: dict[str, Any], *, organisation_id: int, also_about: Iterable[int] = (),
) -> list[int]:
    """Those of every rule, in the order of the rules, each once: whom to
    tell. Not who the response is about, nor those in `also_about` (another
    response is quoted), unless the rule names them on purpose: as an employee,
    or as who sent it."""
    found: dict[int, None] = {}
    subjects = {data["subject"]["id"], *also_about}
    for rule in rules:
        meant = resolve(db, rule, data, organisation_id=organisation_id)
        found.update(dict.fromkeys(i for i in meant if i not in subjects or rule.kind in ("employee", "requester")))
    return list(found)
