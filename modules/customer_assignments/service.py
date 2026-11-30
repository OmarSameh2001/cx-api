"""Forms assigned to customers (T2.5.7).

An assignment asks one customer to answer one form. It gives the customer a
personal signed link (?invite=<token> on the form's public link): answering
through it ties the response to them without asking for their details. The
assignment counts as answered once the customer hands in a response, through
the link or not. Emailing the links is E2.6.2.

Only questionnaires that take customers, have a public link and aren't
anonymous can be assigned: an anonymous form must not tie a response to
anyone.
"""
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from common.errors import AppError
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.customers import repository as customers_repository
from modules.customers import service as customers_service
from modules.forms import access as form_access
from modules.forms import behaviour
from modules.forms import service as forms_service

from . import repository
from .dto import CustomerAssignmentCreate
from .model import FormCustomerAssignment


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _managed_form(db: Session, form_id: int, viewer: EmployeePrincipal):
    form = forms_service.get_form(db, form_id, organisation_id=viewer.organisation_id)
    if not form_access.can_manage_form(viewer, form):
        raise AppError(403, "forms.manage_denied")
    return form


def _ensure_assignable(form) -> None:
    if form.type != "questionnaire" or "customer" not in (form.submitter_type or []):
        raise AppError(409, "customer_assignments.not_for_customers")
    if behaviour.is_anonymous(form):
        raise AppError(409, "customer_assignments.anonymous_form")
    if not form.public_token:
        raise AppError(409, "customer_assignments.no_public_link")


def status_of(assignment: FormCustomerAssignment, now: Optional[datetime] = None) -> str:
    if assignment.answered_at is not None:
        return "answered"
    due = assignment.due_at
    if due is not None:
        if due.tzinfo is None:
            due = due.replace(tzinfo=timezone.utc)
        if due < (now or _now()):
            return "overdue"
    return "pending"


def _finished_responses(db: Session, form_id: int, customer_ids: list[int]) -> dict[int, tuple[int, datetime]]:
    """Each customer's latest finished response to the form: (id, submitted at)."""
    from modules.submissions.model import Submission

    if not customer_ids:
        return {}
    latest = (
        select(Submission.customer_id, func.max(Submission.id).label("id"))
        .where(
            Submission.form_id == form_id, Submission.customer_id.in_(customer_ids),
            Submission.status.in_(("submitted", "late")),
        )
        .group_by(Submission.customer_id)
        .subquery()
    )
    rows = db.execute(
        select(Submission.customer_id, Submission.id, Submission.submitted_at)
        .join(latest, Submission.id == latest.c.id)
    ).all()
    return {cid: (sid, at) for cid, sid, at in rows}


def assign(
    db: Session, *, form_id: int, payload: CustomerAssignmentCreate, viewer: EmployeePrincipal
) -> tuple[list[FormCustomerAssignment], int, int]:
    """Returns (the assignments for the customers sent, created, already assigned)."""
    form = _managed_form(db, form_id, viewer)
    _ensure_assignable(form)
    org = viewer.organisation_id
    found = customers_repository.ids_in_organisation(db, organisation_id=org, customer_ids=payload.customer_ids)
    for customer_id in payload.customer_ids:  # the first missing one, in the order sent
        if customer_id not in found:
            raise AppError(404, "customers.id_not_found", customer_id=customer_id)

    existing = repository.for_form_and_customers(db, form_id=form.id, customer_ids=payload.customer_ids)
    new_ids = [c for c in payload.customer_ids if c not in existing]
    answered = _finished_responses(db, form.id, new_ids)
    rows = []
    for customer_id in new_ids:
        done = answered.get(customer_id)
        rows.append(FormCustomerAssignment(
            organisation_id=org, form_id=form.id, customer_id=customer_id, assigned_by=viewer.id,
            due_at=payload.due_at,
            # already answered before being assigned: nothing left to ask
            submission_id=done[0] if done else None, answered_at=done[1] if done else None,
        ))
    if rows:
        repository.add(db, rows)
        audit.record(
            db, "form.customers_assigned", entity=form,
            data={"customers": len(rows), "due_at": payload.due_at.isoformat() if payload.due_at else None},
        )
    db.commit()
    by_customer = repository.for_form_and_customers(db, form_id=form.id, customer_ids=payload.customer_ids)
    items = [by_customer[c] for c in payload.customer_ids if c in by_customer]
    return items, len(rows), len(existing)


def list_for_form(
    db: Session, *, form_id: int, viewer: EmployeePrincipal, status: Optional[str], limit: int, offset: int
) -> tuple[list[FormCustomerAssignment], int]:
    form = _managed_form(db, form_id, viewer)
    return repository.list_for_form(
        db, organisation_id=viewer.organisation_id, form_id=form.id, status=status, now=_now(),
        limit=limit, offset=offset,
    )


def list_for_customer(
    db: Session, *, customer_id: int, viewer: EmployeePrincipal, limit: int, offset: int
) -> tuple[list[FormCustomerAssignment], int]:
    customers_service.ensure_customer(db, customer_id, viewer.organisation_id)
    return repository.list_for_customer(
        db, organisation_id=viewer.organisation_id, customer_id=customer_id, limit=limit, offset=offset,
    )


def remove(db: Session, *, form_id: int, assignment_id: int, viewer: EmployeePrincipal) -> None:
    """Ends the assignment, and with it the customer's personal link."""
    form = _managed_form(db, form_id, viewer)
    assignment = repository.get(db, assignment_id)
    if assignment is None or assignment.form_id != form.id or assignment.organisation_id != viewer.organisation_id:
        raise AppError(404, "customer_assignments.not_found")
    audit.record(db, "form.customer_assignment_removed", entity=form, data={"assignment_id": assignment.id})
    repository.delete(db, assignment)
    db.commit()


# --- used by public links ---------------------------------------------------------


def invited_customer(db: Session, form, token: Optional[str]):
    """The customer a personal link for this form names, or None without a
    link. A forged link, another form's, or one whose assignment was removed
    raises; all read the same."""
    if not token:
        return None
    named = behaviour.read_invite(form.id, token)
    assignment = repository.get(db, named[0]) if named else None
    if (
        assignment is None
        or assignment.form_id != form.id
        or assignment.customer_id != named[1]
        or assignment.organisation_id != form.organisation_id
    ):
        raise AppError(422, "public_forms.invite_invalid")
    customer = customers_repository.get(db, assignment.customer_id)
    if customer is None or customer.organisation_id != form.organisation_id:
        raise AppError(422, "public_forms.invite_invalid")
    return customer


def mark_answered(db: Session, *, form_id: int, customer_id: int, submission) -> None:
    """The customer handed in a response: their assignment, if any, is done.
    In the caller's transaction (no commit)."""
    assignment = repository.find(db, form_id=form_id, customer_id=customer_id)
    if assignment is not None and assignment.answered_at is None:
        assignment.submission_id = submission.id
        assignment.answered_at = submission.submitted_at or _now()
