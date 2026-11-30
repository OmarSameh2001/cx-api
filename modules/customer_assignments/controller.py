from typing import Optional

from sqlalchemy.orm import Session

from common.dto import Page
from modules.auth.dto import EmployeePrincipal
from modules.forms import behaviour

from . import service
from .dto import (
    CustomerAssignmentCreate, CustomerAssignmentRead, CustomerAssignmentResult, InvitationsCreate, InvitationsResult,
)


def _read(a) -> CustomerAssignmentRead:
    form, customer = a.form, a.customer
    public_token = form.public_token if form is not None else None
    return CustomerAssignmentRead(
        id=a.id, form_id=a.form_id, form_name=form.name if form is not None else None,
        customer_id=a.customer_id,
        customer_name=f"{customer.first_name} {customer.last_name}" if customer is not None else None,
        customer_email=customer.email if customer is not None else None,
        assigned_at=a.assigned_at, due_at=a.due_at, answered_at=a.answered_at,
        submission_id=a.submission_id, status=service.status_of(a),
        email_status=a.email_status, email_sent_at=a.email_sent_at, email_count=a.email_count or 0,
        opened_at=a.opened_at,
        invite_token=behaviour.invite_token(a.form_id, a.customer_id, a.id) if public_token else None,
        public_token=public_token,
    )


def assign(
    db: Session, form_id: int, payload: CustomerAssignmentCreate, viewer: EmployeePrincipal
) -> CustomerAssignmentResult:
    items, created, existing = service.assign(db, form_id=form_id, payload=payload, viewer=viewer)
    return CustomerAssignmentResult(created=created, already_assigned=existing, items=[_read(a) for a in items])


def list_for_form(
    db: Session, form_id: int, viewer: EmployeePrincipal, *, status: Optional[str], limit: int, offset: int
) -> Page[CustomerAssignmentRead]:
    items, total = service.list_for_form(db, form_id=form_id, viewer=viewer, status=status, limit=limit, offset=offset)
    return Page(items=[_read(a) for a in items], total=total, limit=limit, offset=offset)


def list_for_customer(
    db: Session, customer_id: int, viewer: EmployeePrincipal, *, limit: int, offset: int
) -> Page[CustomerAssignmentRead]:
    items, total = service.list_for_customer(db, customer_id=customer_id, viewer=viewer, limit=limit, offset=offset)
    return Page(items=[_read(a) for a in items], total=total, limit=limit, offset=offset)


def remove(db: Session, form_id: int, assignment_id: int, viewer: EmployeePrincipal) -> None:
    service.remove(db, form_id=form_id, assignment_id=assignment_id, viewer=viewer)


def send_invitations(
    db: Session, form_id: int, payload: InvitationsCreate, viewer: EmployeePrincipal
) -> InvitationsResult:
    return service.send_invitations(db, form_id=form_id, payload=payload, viewer=viewer)
