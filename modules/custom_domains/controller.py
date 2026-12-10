from sqlalchemy.orm import Session

from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import CustomDomainCreate, CustomDomainRead


def list_domains(db: Session, employee: EmployeePrincipal) -> list[CustomDomainRead]:
    return [CustomDomainRead.model_validate(r) for r in service.list_domains(db, employee)]


def add_domain(db: Session, payload: CustomDomainCreate, employee: EmployeePrincipal) -> CustomDomainRead:
    return CustomDomainRead.model_validate(service.add_domain(db, payload, employee))


def check_domain(db: Session, domain_id: int, employee: EmployeePrincipal) -> CustomDomainRead:
    return CustomDomainRead.model_validate(service.check_domain(db, domain_id, employee))


def remove_domain(db: Session, domain_id: int, employee: EmployeePrincipal) -> None:
    service.remove_domain(db, domain_id, employee)
