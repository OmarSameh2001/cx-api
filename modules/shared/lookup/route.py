from typing import Literal, Optional

from common.dto import CleanStr
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from common.errors import AppError
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee
from modules.forms import access as form_access

from .customer_lookup import CustomerLookup, search_customers
from .employee_lookup import EmployeeLookup, search_employees
from .form_lookup import FormLookup, search_forms
from .role_lookup import RoleLookup, search_roles
from .unit_lookup import UnitLookup, search_units


router = APIRouter(prefix="/lookups", tags=["lookups"])


# who may look across the whole organisation: picking a manager or a unit
# head means picking people outside one's own units
_ORGANISATION_PICKERS = {"employees:create", "employees:update", "units:create", "units:update"}
# who picks a form without reading forms: the kiosk screen
_FORM_PICKERS = {"kiosks:create", "kiosks:update"}


@router.get("/employees", response_model=list[EmployeeLookup])
def employees_lookup(
    search: Optional[CleanStr] = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    # "units": the caller's unit and the units under it; "organisation": everyone
    # (admins, and people who edit employees or units)
    scope: Literal["units", "organisation"] = Query(default="units"),
    db: Session = Depends(get_db),
    emp: EmployeePrincipal = Depends(current_employee),
):
    if scope == "organisation" or emp.is_admin:
        if not (emp.is_admin or _ORGANISATION_PICKERS & set(emp.permissions or [])):
            raise AppError(403, "auth.permissions_any", needed=", ".join(sorted(_ORGANISATION_PICKERS)))
        unit_ids = None
    else:
        unit_ids = emp.assigned_unit_ids
    return search_employees(
        db, organisation_id=emp.organisation_id, unit_ids=unit_ids, search=search, limit=limit
    )


@router.get("/customers", response_model=list[CustomerLookup])
def customers_lookup(
    search: Optional[CleanStr] = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    emp: EmployeePrincipal = Depends(current_employee),
):
    # names and part of an email: for those who may see customers
    if not (emp.is_admin or "customers:read" in (emp.permissions or [])):
        raise AppError(403, "auth.permissions_any", needed="customers:read")
    return search_customers(db, organisation_id=emp.organisation_id, search=search, limit=limit)


@router.get("/units", response_model=list[UnitLookup])
def units_lookup(
    search: Optional[CleanStr] = Query(default=None),
    # e.g. "branch"
    type: Optional[str] = Query(default=None, max_length=64),
    limit: int = Query(default=20, ge=1, le=100),
    # "visible": the units the caller may see (all of them for admins);
    # "assignable": the units the caller may put an employee in, their own
    # unit and those under it, admins too (what employees.service checks)
    scope: Literal["visible", "assignable"] = Query(default="visible"),
    db: Session = Depends(get_db),
    emp: EmployeePrincipal = Depends(current_employee),
):
    if scope == "assignable":
        allowed_ids = list(emp.assigned_unit_ids or [])
    else:
        allowed_ids = None if emp.is_admin else emp.assigned_unit_ids
    return search_units(
        db,
        allowed_ids=allowed_ids,
        organisation_id=emp.organisation_id,
        search=search,
        type=type,
        limit=limit,
    )


@router.get("/forms", response_model=list[FormLookup])
def forms_lookup(
    search: Optional[CleanStr] = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    emp: EmployeePrincipal = Depends(current_employee),
):
    # form names: for whoever may read every form (as /forms), and for the
    # pickers that choose one (a kiosk's form), limited to the caller's units
    if form_access.can_read_all_forms(emp):
        allowed = None
    elif _FORM_PICKERS & set(emp.permissions or []):
        allowed = sorted(set(emp.assigned_unit_ids or []) | ({emp.unit_id} if emp.unit_id is not None else set()))
    else:
        raise AppError(403, "auth.permissions_any", needed=", ".join(sorted({"forms:read", *_FORM_PICKERS})))
    return search_forms(
        db,
        organisation_id=emp.organisation_id,
        allowed_unit_ids=allowed,
        search=search,
        limit=limit,
    )


@router.get("/roles", response_model=list[RoleLookup])
def roles_lookup(
    search: Optional[CleanStr] = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    emp: EmployeePrincipal = Depends(current_employee),
):
    return search_roles(db, organisation_id=emp.organisation_id, search=search, limit=limit)
