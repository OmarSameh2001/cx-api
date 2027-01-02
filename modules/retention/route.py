from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from common import at_once
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import CustomerEraseResult, CustomerExport, EraseRequest, RetentionSettings

# Organisation admin only (checked in the service): the organisation is always
# the caller's, from the token.
router = APIRouter(prefix="/retention", tags=["retention"])

EXPORTS_PER_MINUTE = 10


@router.get("/settings", response_model=RetentionSettings)
def get_settings(db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    return controller.get_settings(db, employee)


@router.put("/settings", response_model=RetentionSettings)
def update_settings(
    payload: RetentionSettings,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """Responses older than retention_days are deleted or anonymised each day;
    no retention_days keeps them for ever."""
    return controller.update_settings(db, payload, employee)


@router.get("/customers/{customer_id}/export", response_model=CustomerExport)
def export_customer(
    customer_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)
):
    with at_once.turn(employee.organisation_id, "export", rate=(f"customer-export:{employee.id}", EXPORTS_PER_MINUTE)):
        return controller.export_customer(db, customer_id, employee)


@router.post("/customers/{customer_id}/erase", response_model=CustomerEraseResult)
def erase_customer(
    customer_id: int,
    payload: EraseRequest,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.erase_customer(db, customer_id, payload, employee)
