"""Whom an employee may find by name. The pickers (route.py) go by it, and so
does whatever shows a name for an id somebody typed."""

from typing import Optional

from modules.auth.dto import EmployeePrincipal

# who may look across the whole organisation: picking a manager or a unit
# head means picking people outside one's own units
ORGANISATION_PICKERS = frozenset({"employees:create", "employees:update", "units:create", "units:update"})


def employee_units(emp: EmployeePrincipal) -> Optional[list[int]]:
    """The units whose people they may find; None: everyone in the organisation."""
    if emp.is_admin or ORGANISATION_PICKERS & set(emp.permissions or []):
        return None
    return list(emp.assigned_unit_ids or [])


def visible_units(emp: EmployeePrincipal) -> Optional[list[int]]:
    """The units they may find; None: every one of the organisation."""
    return None if emp.is_admin else list(emp.assigned_unit_ids or [])
