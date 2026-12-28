from typing import Optional

from sqlalchemy.orm import Session

from common.dto import Page
from modules.auth.dto import EmployeePrincipal
from modules.submissions import service as submissions_service
from modules.submissions.dto import SubmissionRead

from . import service
from .dto import CustomerCreate, CustomerRead, CustomerSummary, CustomerUpdate


def _with_stats(model, customer, stats: tuple):
    count, last = stats
    return model.model_validate(customer).model_copy(update={"responses": count, "last_response_at": last})


def list_customers(
    db: Session, *, viewer: EmployeePrincipal, search: Optional[str], limit: int, offset: int
) -> Page[CustomerSummary]:
    items, total, stats = service.list_customers(
        db, organisation_id=viewer.organisation_id, search=search, limit=limit, offset=offset,
    )
    rows = [_with_stats(CustomerSummary, c, stats.get(c.id, (0, None))) for c in items]
    return Page(items=rows, total=total, limit=limit, offset=offset)


def get_customer(db: Session, customer_id: int, viewer: EmployeePrincipal) -> CustomerRead:
    customer, stats = service.get_customer(db, customer_id, viewer.organisation_id)
    return _with_stats(CustomerRead, customer, stats)


def create_customer(db: Session, payload: CustomerCreate, viewer: EmployeePrincipal) -> CustomerRead:
    customer = service.create_customer(db, payload=payload, organisation_id=viewer.organisation_id)
    return _with_stats(CustomerRead, customer, (0, None))


def update_customer(
    db: Session, customer_id: int, payload: CustomerUpdate, viewer: EmployeePrincipal
) -> CustomerRead:
    service.update_customer(db, customer_id, viewer.organisation_id, payload=payload)
    return get_customer(db, customer_id, viewer)


def delete_customer(db: Session, customer_id: int, viewer: EmployeePrincipal) -> None:
    service.delete_customer(db, customer_id, viewer.organisation_id)


def list_responses(
    db: Session, customer_id: int, viewer: EmployeePrincipal, *, limit: int, offset: int
) -> Page[SubmissionRead]:
    items, total = service.list_responses(db, customer_id=customer_id, viewer=viewer, limit=limit, offset=offset)
    runs = submissions_service.workflow_decisions(db, items)
    rows = [submissions_service.serialize_read(s, principal=viewer, runs=runs) for s in items]
    return Page(items=rows, total=total, limit=limit, offset=offset)
