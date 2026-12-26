"""Customers (T2.5.4): the people who answer an organisation's public forms.
They never sign in. Each organisation has its own; email is unique within
it. Public submissions create them on first contact (public_api); staff add,
edit and import them here."""
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.errors import AppError
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.forms import access as form_access
from modules.submissions import repository as submissions_repository

from . import repository
from .dto import CustomerCreate, CustomerUpdate
from .model import Customer


def ensure_customer(db: Session, customer_id: int, organisation_id: int) -> Customer:
    """The organisation's customer; another organisation's is missing (404)."""
    customer = repository.get(db, customer_id)
    if customer is None or customer.organisation_id != organisation_id:
        raise AppError(404, "customers.not_found")
    return customer


def _ensure_unique(
    db: Session, organisation_id: int, *, email: Optional[str], external_id: Optional[str],
    customer_id: Optional[int] = None,
) -> None:
    if email:
        existing = repository.get_by_email(db, organisation_id=organisation_id, email=email)
        if existing is not None and existing.id != customer_id:
            raise AppError(409, "customers.email_in_use")
    if external_id:
        existing = repository.get_by_external_id(db, organisation_id=organisation_id, external_id=external_id)
        if existing is not None and existing.id != customer_id:
            raise AppError(409, "customers.external_id_in_use")


def list_customers(
    db: Session, *, organisation_id: int, search: Optional[str], limit: int, offset: int
) -> tuple[list[Customer], int, dict]:
    items = repository.list_customers(db, organisation_id=organisation_id, search=search, limit=limit, offset=offset)
    total = repository.count_customers(db, organisation_id=organisation_id, search=search)
    stats = repository.response_stats(db, [c.id for c in items])
    return items, total, stats


def get_customer(db: Session, customer_id: int, organisation_id: int) -> tuple[Customer, tuple]:
    customer = ensure_customer(db, customer_id, organisation_id)
    return customer, repository.response_stats(db, [customer.id]).get(customer.id, (0, None))


def create_customer(db: Session, *, payload: CustomerCreate, organisation_id: int) -> Customer:
    _ensure_unique(db, organisation_id, email=str(payload.email), external_id=payload.external_id)
    try:
        customer = repository.create(
            db, organisation_id=organisation_id, email=str(payload.email),
            first_name=payload.first_name, last_name=payload.last_name,
            phone=payload.phone, external_id=payload.external_id,
        )
    except IntegrityError:
        db.rollback()
        raise AppError(409, "customers.email_in_use")
    audit.record_created(db, customer)
    db.commit()
    return repository.get(db, customer.id)


def update_customer(db: Session, customer_id: int, organisation_id: int, *, payload: CustomerUpdate) -> Customer:
    customer = ensure_customer(db, customer_id, organisation_id)
    data = payload.model_dump(exclude_unset=True)
    for required in ("first_name", "last_name", "email"):
        if required in data and data[required] is None:
            data.pop(required)
    if not data:
        return customer
    if "email" in data:
        data["email"] = str(data["email"]).strip().lower()
    for key in ("first_name", "last_name"):
        if key in data:
            data[key] = data[key].strip()
    _ensure_unique(
        db, organisation_id, email=data.get("email"), external_id=data.get("external_id"),
        customer_id=customer.id,
    )
    before = audit.snapshot(customer)
    repository.update(db, customer, data=data)
    audit.record_changes(db, customer, before)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise AppError(409, "customers.email_in_use")
    return repository.get(db, customer_id)


def delete_customer(db: Session, customer_id: int, organisation_id: int) -> None:
    customer = ensure_customer(db, customer_id, organisation_id)
    audit.record_deleted(db, customer)
    repository.delete(db, customer)
    try:
        db.commit()
    except IntegrityError:
        # their responses still point at them: they are part of the results
        db.rollback()
        raise AppError(409, "customers.in_use")


def list_responses(
    db: Session, *, customer_id: int, viewer: EmployeePrincipal, limit: int, offset: int
) -> tuple[list, int]:
    """The customer's responses (T2.5.4). The admin sees them all, other
    reviewers (submissions:read) those of their units and forms they created;
    anyone else only those to forms they created, as on the submissions list."""
    from modules.submissions import service as submissions_service

    ensure_customer(db, customer_id, viewer.organisation_id)
    created_by = None if form_access.can_review_all(viewer) else viewer.id
    args = dict(customer_id=customer_id, organisation_id=viewer.organisation_id, form_created_by=created_by)
    # none to a form that is anonymous now: this list says who sent them
    args["conditions"] = [submissions_repository.sender_may_be_told()]
    if created_by is None:
        # a unit's reviewer: their units' responses only (M5)
        args["conditions"] += submissions_service.reviewer_conditions(viewer)
    items = submissions_repository.list_submissions(db, **args, sort_by="started_at", limit=limit, offset=offset)
    total = submissions_repository.count_submissions(db, **args)
    return items, total
