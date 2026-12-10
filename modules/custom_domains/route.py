from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.orm import Session

from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import CustomDomainCreate, CustomDomainRead

router = APIRouter(prefix="/custom-domains", tags=["custom domains"])


@router.get("", response_model=list[CustomDomainRead])
def list_domains(db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    """The organisation's own domains for its respondent pages (T2.10.17).
    Anyone in it may see them (the builder offers links on them); only its
    admin adds, checks and removes them."""
    return controller.list_domains(db, employee)


@router.post("", response_model=CustomDomainRead, status_code=status.HTTP_201_CREATED)
def add_domain(
    payload: CustomDomainCreate, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.add_domain(db, payload, employee)


@router.post("/{domain_id}/check", response_model=CustomDomainRead)
def check_domain(domain_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    """Looks at the domain's DNS again; verified once its records are in."""
    return controller.check_domain(db, domain_id, employee)


@router.delete("/{domain_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_domain(domain_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    controller.remove_domain(db, domain_id, employee)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
