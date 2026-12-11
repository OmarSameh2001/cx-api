"""Forms assigned to customers (T2.5.7).

An assignment asks one customer to answer one form. It gives the customer a
personal signed link (?invite=<token> on the form's public link): answering
through it ties the response to them without asking for their details. The
assignment counts as answered once the customer hands in a response, through
the link or not. The link can be emailed (T2.6.2): the assignment then says
whether the email was sent, when the link was first opened, and when they
answered. "Opened" is the personal link's form being loaded, not a tracking
picture in the email, which mail programs block or load by themselves.

Only questionnaires that take customers, have a public link and aren't
anonymous can be assigned: an anonymous form must not tie a response to
anyone.
"""
import re
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from common.errors import AppError
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.customers import repository as customers_repository
from modules.custom_domains import service as custom_domains
from modules.customers import service as customers_service
from modules.forms import access as form_access
from modules.forms import behaviour
from modules.forms import service as forms_service
from modules.notifications import service as notifications

from . import repository
from .dto import MAX_INVITATIONS_PER_CALL, CustomerAssignmentCreate, InvitationsCreate, InvitationsResult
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
    _cancel_email(db, assignment)
    repository.delete(db, assignment)
    db.commit()


# --- emailing the personal links (T2.6.2) ------------------------------------------

# an unanswered customer is emailed at most once in this long, so a second
# click (or a second colleague) doesn't email everyone twice
RESEND_AFTER = timedelta(hours=24)
INVITATION, INVITATION_DUE = "form.invitation", "form.invitation_due"


def _one_line(text: Optional[str]) -> str:
    # names end up in the subject, which is a single header line
    return " ".join((text or "").split())


PHONE_PATTERN = re.compile(r"^\+[1-9][0-9]{6,14}$")


def _phone_of(customer) -> Optional[str]:
    """The customer's number as providers want it (E.164), else None."""
    digits = re.sub(r"[\s().-]", "", customer.phone or "")
    return digits if PHONE_PATTERN.match(digits) else None


def _ensure_taking_responses(db: Session, form) -> None:
    if not form.is_active or form.is_archived or form.current_version is None:
        raise AppError(409, "customer_assignments.form_closed")
    # a form that has its response limit (T2.11.8) takes no more, so no invitations either
    from modules.submissions import repository as submissions_repository

    responses = (
        submissions_repository.count_responses(db, form.id)
        if behaviour.settings_of(form).response_limit is not None else None
    )
    if behaviour.availability(form, responses=responses) == behaviour.CLOSED:
        raise AppError(409, "customer_assignments.form_closed")


def _invitation_link(form, assignment: FormCustomerAssignment, origin: Optional[str]) -> str:
    """On the organisation's own domain once one is verified (T2.10.17), else
    a path the app's address is put before when sent."""
    token = behaviour.invite_token(form.id, assignment.customer_id, assignment.id)
    return f"{origin or ''}/public/form/{quote(form.public_token, safe='')}?invite={quote(token, safe='')}"


def send_invitations(
    db: Session, *, form_id: int, payload: InvitationsCreate, viewer: EmployeePrincipal
) -> InvitationsResult:
    """Queues an email with their personal link to each customer picked, or to
    everyone who hasn't answered. The worker sends them."""
    form = _managed_form(db, form_id, viewer)
    _ensure_assignable(form)
    _ensure_taking_responses(db, form)
    channel = payload.channel

    now = _now()
    cutoff = now - RESEND_AFTER
    scope = dict(organisation_id=viewer.organisation_id, form_id=form.id)
    more = False
    # what isn't this organisation's is answered not found before anything
    # else (the channel being off included) says whether it exists
    if payload.assignment_ids is not None:
        picked = repository.lock_by_ids(db, assignment_ids=payload.assignment_ids, **scope)
        if len(picked) != len(payload.assignment_ids):
            raise AppError(404, "customer_assignments.not_found")
    if not notifications.channel_enabled(channel):
        raise AppError(409, "customer_assignments.email_off" if channel == "email" else "customer_assignments.channel_off")
    if payload.assignment_ids is None:
        picked = repository.lock_to_invite(
            db, emailed_before=cutoff, limit=MAX_INVITATIONS_PER_CALL + 1, **scope,
        )
        more = len(picked) > MAX_INVITATIONS_PER_CALL
        picked = picked[:MAX_INVITATIONS_PER_CALL]

    answered = [a for a in picked if a.answered_at is not None]
    recent = [
        a for a in picked
        if a.answered_at is None and a.email_status != "failed"
        and a.email_queued_at is not None and a.email_queued_at >= cutoff
    ]
    # SMS and WhatsApp need a phone number in international form (+<country><number>)
    unreachable = [
        a for a in picked
        if channel != "email" and a.answered_at is None and not _phone_of(a.customer)
    ]
    left_out = {a.id for a in answered} | {a.id for a in recent} | {a.id for a in unreachable}
    sending = [a for a in picked if a.id not in left_out]

    organisation = _one_line(form.organisations.name if form.organisations is not None else "")
    queued = []
    origin = custom_domains.public_origin(db, viewer.organisation_id) if sending else None
    for a in sending:
        params = {
            "form": _one_line(form.name), "organisation": organisation,
            "name": _one_line(a.customer.first_name),
            "message": f"{payload.message}\n\n" if payload.message else "",
        }
        if a.due_at is not None:
            params["due"] = a.due_at.astimezone(timezone.utc).strftime("%Y-%m-%d")
        queued.append(notifications.queue_direct(
            db, organisation_id=viewer.organisation_id, channel=channel,
            address=a.customer.email if channel == "email" else _phone_of(a.customer),
            template=INVITATION_DUE if a.due_at is not None else INVITATION, params=params,
            link=_invitation_link(form, a, origin), locale=payload.locale,
        ))
    if queued:
        db.flush()  # the assignments point at their deliveries
        for a, delivery in zip(sending, queued):
            a.email_status = "queued"
            a.email_queued_at = now
            a.email_count = (a.email_count or 0) + 1
            a.email_delivery_id = delivery.id
        # how many, never who: addresses are personal data
        audit.record(db, "form.invitations_sent", entity=form, data={"customers": len(queued), **({} if channel == "email" else {"channel": channel})})
    db.commit()
    return InvitationsResult(
        queued=len(queued), already_answered=len(answered), recently_emailed=len(recent), no_phone=len(unreachable), more=more,
    )


def record_email_result(db: Session, delivery) -> None:
    """How an invitation's email went (a notifications result listener). Only
    the assignment's latest email counts. No commit."""
    assignment = repository.by_delivery(db, organisation_id=delivery.organisation_id, delivery_id=delivery.id)
    if assignment is None:
        return
    if delivery.status == "sent":
        assignment.email_status = "sent"
        assignment.email_sent_at = delivery.sent_at or _now()
    elif delivery.status == "failed":
        assignment.email_status = "failed"


def _cancel_email(db: Session, assignment: FormCustomerAssignment) -> None:
    """An email still waiting to be sent isn't: it would ask for an answer
    already given, or carry a link that no longer works. No commit."""
    if assignment.email_status == "queued" and assignment.email_delivery_id is not None:
        if notifications.cancel(db, assignment.email_delivery_id):
            # as if it was never emailed
            assignment.email_status = None
            assignment.email_queued_at = None
            assignment.email_count = max(0, (assignment.email_count or 0) - 1)


def mark_opened(db: Session, *, form_id: int, customer_id: int) -> Optional[FormCustomerAssignment]:
    """The customer's personal link was opened; the first time is kept.
    Returns their assignment."""
    assignment = repository.find(db, form_id=form_id, customer_id=customer_id)
    if assignment is not None and assignment.opened_at is None:
        assignment.opened_at = _now()
        db.commit()
    return assignment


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
        _cancel_email(db, assignment)
