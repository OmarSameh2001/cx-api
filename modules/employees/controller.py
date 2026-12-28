from sqlalchemy.orm import Session

from common.dto import Page
from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import EmployeeBrief, EmployeeCreate, EmployeeRead, EmployeeSummary, EmployeeUpdate, OpenTasks


def list_employees(
    db: Session,
    *,
    organisation_id: int,
    assigned_unit_ids: list[int],
    limit: int,
    offset: int,
    whole_organisation: bool = False,
) -> Page[EmployeeSummary]:
    items, total = service.list_employees(
        db,
        organisation_id=organisation_id,
        assigned_unit_ids=assigned_unit_ids,
        limit=limit,
        offset=offset,
        whole_organisation=whole_organisation,
    )
    summaries: list[EmployeeSummary] = []
    for e in items:
        summary = EmployeeSummary.model_validate(e)
        summary.role_name = e.role.name if e.role else None
        summary.unit_name = e.unit.name if e.unit else None
        summary.manager_name = f"{e.manager.first_name} {e.manager.last_name}" if e.manager else None
        summaries.append(summary)
    return Page(items=summaries, total=total, limit=limit, offset=offset)


def get_employee(
    db: Session, employee_id: int, organisation_id: int, assigned_unit_ids: list[int]
) -> EmployeeRead:
    return EmployeeRead.model_validate(
        service.get_employee(db, employee_id, organisation_id, assigned_unit_ids)
    )


def create_employee(db: Session, payload: EmployeeCreate, actor: EmployeePrincipal) -> EmployeeRead:
    return EmployeeRead.model_validate(service.create_employee(db, payload=payload, actor=actor))


def update_employee(
    db: Session, employee_id: int, payload: EmployeeUpdate, actor: EmployeePrincipal
) -> EmployeeRead:
    return EmployeeRead.model_validate(
        service.update_employee(db, employee_id=employee_id, payload=payload, actor=actor)
    )


def open_tasks(db: Session, employee_id: int, actor: EmployeePrincipal) -> OpenTasks:
    return OpenTasks(count=service.open_tasks(db, employee_id=employee_id, actor=actor))


def delete_employee(db: Session, employee_id: int, actor: EmployeePrincipal) -> None:
    service.delete_employee(db, employee_id=employee_id, actor=actor)


def _brief(e) -> EmployeeBrief:
    return EmployeeBrief.model_validate(e).model_copy(update={"unit_name": e.unit.name if e.unit else None})


def direct_reports(db: Session, employee_id: int, actor: EmployeePrincipal) -> list[EmployeeBrief]:
    rows = service.direct_reports(db, employee_id, actor.organisation_id, actor.assigned_unit_ids)
    return [_brief(e) for e in rows]


def management_chain(db: Session, employee_id: int, actor: EmployeePrincipal) -> list[EmployeeBrief]:
    rows = service.management_chain(db, employee_id, actor.organisation_id, actor.assigned_unit_ids)
    return [_brief(e) for e in rows]
