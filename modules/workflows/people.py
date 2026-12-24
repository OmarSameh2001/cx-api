"""Who a workflow's people rules mean (E3.4): the line manager, a unit's head,
who holds a role in a unit, a named employee, or who sent the response.

Only active employees of the organisation are returned, by id. What finding
nobody means is the caller's to decide: a message goes to no one, while an
approval can't go on.
"""

from typing import Any, Iterable

from sqlalchemy.orm import Session

from modules.employees import repository as employees_repository
from modules.units import repository as units_repository


def _candidates(db: Session, rule: Any, data: dict[str, Any], organisation_id: int) -> list[int]:
    if rule.kind == "employee":
        return [rule.employee_id] if rule.employee_id is not None else []
    # {"id", "unit"} of who sent it or who it is about; null where unknown, as
    # on an anonymous response
    about = data["requester" if rule.kind == "requester" else rule.of]
    if rule.kind == "requester":
        return [about["id"]] if about["id"] is not None else []
    if rule.kind == "manager":
        if about["id"] is None:
            return []
        chain = employees_repository.management_chain_ids(db, about["id"], organisation_id)
        return chain[rule.levels - 1:rule.levels]

    unit_id = rule.unit_id if rule.unit_id is not None else about["unit"]
    if unit_id is None:
        return []  # never the whole organisation instead
    if rule.kind == "unit_head":
        unit = units_repository.get_unit(db, unit_id)
        head = unit.head_employee_id if unit is not None and unit.organisation_id == organisation_id else None
        return [head] if head is not None else []
    if rule.kind == "role":
        if rule.role_id is None:
            return []
        return employees_repository.active_ids_with_role(
            db, role_id=rule.role_id, unit_id=unit_id, organisation_id=organisation_id,
        )
    raise ValueError(f"unknown people rule {rule.kind!r}")


def resolve(db: Session, rule: Any, data: dict[str, Any], *, organisation_id: int) -> list[int]:
    """The employees one PersonRule means. `data` is what the workflow's rules
    read (context.build): its requester and subject."""
    found = _candidates(db, rule, data, organisation_id)
    active = employees_repository.active_ids_in_organisation(db, found, organisation_id)
    return [i for i in found if i in active]


def resolve_all(db: Session, rules: Iterable[Any], data: dict[str, Any], *, organisation_id: int) -> list[int]:
    """Those of every rule, in the order of the rules, each once."""
    found: dict[int, None] = {}
    for rule in rules:
        found.update(dict.fromkeys(resolve(db, rule, data, organisation_id=organisation_id)))
    return list(found)
