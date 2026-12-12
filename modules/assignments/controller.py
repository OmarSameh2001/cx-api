from typing import Optional

from sqlalchemy.orm import Session

from common.dto import Page
from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import AssignmentCreate, AssignmentRead, AssignmentUpdate


def list_assignments(
    db: Session,
    *,
    actor: EmployeePrincipal,
    user_id: Optional[int],
    unit_id: Optional[int],
    assigned_by: Optional[int],
    limit: int,
    offset: int,
) -> Page[AssignmentRead]:
    items, total = service.list_assignments(
        db,
        actor=actor,
        user_id=user_id,
        unit_id=unit_id,
        assigned_by=assigned_by,
        limit=limit,
        offset=offset,
    )
    return Page(
        items=[AssignmentRead.model_validate(a) for a in items],
        total=total,
        limit=limit,
        offset=offset,
    )


def get_assignment(db: Session, assignment_id: int, actor: EmployeePrincipal) -> AssignmentRead:
    return AssignmentRead.model_validate(service.get_assignment(db, assignment_id, actor))


def create_assignment(db: Session, payload: AssignmentCreate, actor: EmployeePrincipal) -> AssignmentRead:
    return AssignmentRead.model_validate(service.create_assignment(db, payload=payload, actor=actor))


def update_assignment(
    db: Session, assignment_id: int, payload: AssignmentUpdate, actor: EmployeePrincipal
) -> AssignmentRead:
    assignment = service.update_assignment(db, assignment_id=assignment_id, payload=payload, actor=actor)
    return AssignmentRead.model_validate(assignment)


def delete_assignment(db: Session, assignment_id: int, actor: EmployeePrincipal) -> None:
    service.delete_assignment(db, assignment_id=assignment_id, actor=actor)
