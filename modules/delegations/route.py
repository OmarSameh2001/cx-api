from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy.orm import Session

from common.dto import Page
from common.rate_limit import enforce
from config import WorkflowsEnv
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import DelegationCreate, DelegationRead, NamedRef

# One's own need no permission, like one's own tasks. Anybody else's are an
# admin's (checked in the service), always within the caller's organisation.
router = APIRouter(prefix="/delegations", tags=["delegations"])

CREATES_PER_MINUTE = WorkflowsEnv.DELEGATIONS_PER_MINUTE
CREATES_PER_HOUR = WorkflowsEnv.DELEGATIONS_PER_HOUR

DelegationId = Annotated[int, Path(ge=1, le=9_223_372_036_854_775_807)]


@router.get("", response_model=Page[DelegationRead])
def list_delegations(
    scope: Literal["mine", "all"] = "mine",
    ended: bool = False,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """`mine`: where the caller gives or gets the tasks. `all`: the whole
    organisation's, for an admin. `ended`: those that are over, instead of the others."""
    return controller.list_delegations(db, employee, everyone=scope == "all", ended=ended, limit=limit, offset=offset)


@router.get("/workflows", response_model=list[NamedRef])
def list_workflows(
    employee_id: Optional[int] = Query(default=None, ge=1, le=2_147_483_647),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The workflows a delegation of this employee, or the caller's, can be for."""
    return controller.list_workflows(db, employee, employee_id=employee_id)


@router.post("", response_model=DelegationRead, status_code=201)
def create(
    payload: DelegationCreate,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    enforce(f"delegation-create:{employee.id}", CREATES_PER_MINUTE, 60)
    enforce(f"delegation-create-hour:{employee.id}", CREATES_PER_HOUR, 3600)
    return controller.create(db, payload, employee)


@router.post("/{delegation_id}/end", response_model=DelegationRead)
def end(
    delegation_id: DelegationId,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Ends it now. What is still open goes back with the next run of the job."""
    return controller.end(db, delegation_id, employee)
