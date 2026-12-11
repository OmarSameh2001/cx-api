from sqlalchemy.orm import Session

from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import CustomerEraseResult, CustomerExport, EraseRequest, RetentionSettings


def get_settings(db: Session, viewer: EmployeePrincipal) -> RetentionSettings:
    return service.get_settings(db, viewer=viewer)


def update_settings(db: Session, payload: RetentionSettings, viewer: EmployeePrincipal) -> RetentionSettings:
    return service.update_settings(db, viewer=viewer, payload=payload)


def export_customer(db: Session, customer_id: int, viewer: EmployeePrincipal) -> CustomerExport:
    return service.export_customer(db, viewer=viewer, customer_id=customer_id)


def erase_customer(
    db: Session, customer_id: int, payload: EraseRequest, viewer: EmployeePrincipal
) -> CustomerEraseResult:
    return service.erase_customer(db, viewer=viewer, customer_id=customer_id, mode=payload.mode)
