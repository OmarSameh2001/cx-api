from sqlalchemy.orm import Session

from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import LookupListCreate, LookupListRead, LookupListSummary, LookupListUpdate


def list_lists(db: Session, employee: EmployeePrincipal) -> list[LookupListSummary]:
    return [
        LookupListSummary(id=r.id, name=r.name, item_count=len(r.items or []))
        for r in service.list_lists(db, employee.organisation_id)
    ]


def get_list(db: Session, list_id: int, employee: EmployeePrincipal) -> LookupListRead:
    return LookupListRead.model_validate(service.get_list(db, list_id, employee.organisation_id))


def create_list(db: Session, payload: LookupListCreate, employee: EmployeePrincipal) -> LookupListRead:
    row = service.create_list(db, payload, organisation_id=employee.organisation_id, actor_id=employee.id)
    return LookupListRead.model_validate(row)


def update_list(db: Session, list_id: int, payload: LookupListUpdate, employee: EmployeePrincipal) -> LookupListRead:
    row = service.update_list(db, list_id, payload, organisation_id=employee.organisation_id)
    return LookupListRead.model_validate(row)


def delete_list(db: Session, list_id: int, employee: EmployeePrincipal) -> None:
    service.delete_list(db, list_id, organisation_id=employee.organisation_id)
