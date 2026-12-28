import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.db_scope import enter_organisation
from common.dto import is_clean_text
from common.errors import AppError
from common.services import captcha
from config import FormsEnv
from db import system_session
from modules.customer_assignments import service as assignments
from modules.customers import repository as customers_repository
from modules.customers.model import Customer
from modules.forms import behaviour
from modules.forms import repository as forms_repository
from modules.forms.model import Form, PublishedForm
from modules.forms import service as forms_service
from modules.forms.service import as_answered, published
from modules.submissions import receipt
from modules.submissions.dto import RespondentConsent
from modules.submissions import repository as submissions_repository
from modules.files.service import PublicActor
from modules.submissions import service as submissions_service
from modules.submissions import subject as subjects
from modules.submissions.answer_rules import validate_answer_values
from modules.submissions.model import Submission
from modules.submissions.service import (
    GRACE,
    _answerable_ids,
    _prune_to_path,
    _validate_required,
    grade_path,
    path_of,
    record_results,
)

from .dto import (
    CaptchaWidget,
    PublicCustomer,
    PublicDraft,
    PublicDraftCustomer,
    PublicDraftRead,
    PublicDraftSave,
    PublicDraftUpdate,
    PublicEditRequest,
    PublicForm,
    PublicInvite,
    PublicResponse,
    PublicSubject,
    PublicSubmitRequest,
    PublicSubmitResponse,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _get_form_for_public(db: Session, token: str) -> PublishedForm:
    """The form behind a public link, as its current version: respondents
    always answer what was last published, never the draft."""
    if not is_clean_text(token):
        raise AppError(404, "forms.not_found")
    from common import request_context
    from modules.custom_domains import service as custom_domains

    # Nobody is signed in, so the link says which organisation this is. Only
    # that is asked across organisations; from there on the request works for
    # the one organisation, like a signed-in one.
    with system_session() as system_db:
        organisation_id = forms_repository.organisation_of_token(system_db, token)
        if organisation_id is None:
            raise AppError(404, "forms.not_found")
        # on an organisation's own domain only its forms exist (T2.10.17): asked
        # first, so another's can't even be told apart from a closed one
        custom_domains.ensure_form_on_its_domain(system_db, request_context.current().origin, organisation_id)
    enter_organisation(db, organisation_id)
    form = forms_repository.get_form_by_token(db, token)
    if form is None:
        raise AppError(404, "forms.not_found")
    if form.is_archived or not form.is_active:
        raise AppError(409, "public_forms.closed")
    # an ended subscription closes every public link, customer link and kiosk
    # (they all come through here); respondents are told only that the form
    # isn't taking responses
    from modules.subscriptions import service as subscriptions

    if not subscriptions.organisation_is_active(db, form.organisation_id):
        raise AppError(409, "public_forms.closed")
    if form.type != "questionnaire":
        raise AppError(403, "public_forms.no_public_link")
    if "customer" not in (form.submitter_type or []):
        raise AppError(403, "public_forms.no_customers")
    view = published(form)
    if view is None:
        raise AppError(409, "public_forms.closed")
    return view


def get_public_form(db: Session, token: str) -> PublishedForm:
    return _get_form_for_public(db, token)


# --- what the respondent is served -------------------------------------------------


def _serve(db: Session, view, *, order: Optional[dict] = None, hidden: Optional[dict] = None) -> PublicForm:
    """A version as respondents get it, with the settings they need, the
    attempt's order and what its logic needs."""
    from modules.forms import logic
    from modules.forms.service import media_for

    s = behaviour.settings_of(view)
    read = logic.for_respondent(PublicForm.model_validate(view), view, hidden)
    behaviour.apply_order(read.fields, order)
    window = behaviour.edit_window(view)
    widget = captcha.widget() if s.captcha else None
    from modules.organisations import service as organisations

    return read.model_copy(update={
        "media": media_for(db, view),
        "brand": organisations.brand_for(db, view.organisation_id),
        "opens_at": s.opens_at,
        "closes_at": s.closes_at,
        "anonymous": behaviour.is_anonymous(view),
        "allow_resume": s.allow_resume,
        "show_progress": s.show_progress,
        "hide_question_numbers": s.hide_question_numbers,
        "consent": RespondentConsent(**s.consent.model_dump()) if s.consent else None,
        "email_receipt": receipt.wanted(view),
        "layout": s.layout,
        "language": s.language,
        "edit_window_minutes": int(window.total_seconds() // 60) if window else None,
        "captcha": CaptchaWidget(**widget) if widget else None,
    })


def _subject_view(db: Session, form, about: "subjects.Subject") -> tuple[Optional[PublicSubject], bool]:
    """What the respondent is told the response is about, and whether the
    form needs a subject this link doesn't give (they can't pick one)."""
    from modules.employees import repository as employees_repository
    from modules.units import repository as units_repository

    employee_mode, unit_mode = subjects.modes(form)
    missing = (employee_mode == "required" and about.employee_id is None) or (
        unit_mode == "required" and about.unit_id is None
    )
    if about.empty:
        return None, missing
    employee = employees_repository.get_employee(db, about.employee_id) if about.employee_id else None
    unit = units_repository.get_unit(db, about.unit_id) if about.unit_id else None
    return PublicSubject(
        employee_name=f"{employee.first_name} {employee.last_name}" if employee else None,
        unit_name=unit.name if unit else None,
    ), missing


def _invite_view(db: Session, form, invite: Optional[str]) -> Optional[PublicInvite]:
    customer = assignments.invited_customer(db, form, invite)
    if customer is None:
        return None
    # only the respondent's browser loads the form: mail scanners don't run the page
    assignment = assignments.mark_opened(db, form_id=form.id, customer_id=customer.id)
    answered = bool(assignment and assignment.answered_at)
    limit = behaviour.max_attempts(form)
    used = submissions_repository.count_finalized_attempts(
        db, form_id=form.id, user_id=None, customer_id=customer.id,
    ) if answered and limit is not None else 0
    return PublicInvite(
        first_name=customer.first_name, answered=answered, can_answer=limit is None or used < limit,
    )


def public_form_read(
    db: Session, token: str, *, attempt: Optional[str] = None, prefill: Optional[str] = None,
    invite: Optional[str] = None,
) -> PublicForm:
    """The form behind a public link, with links to its pictures. Outside its
    dates it comes without questions, saying why (T2.2.1)."""
    view = _get_form_for_public(db, token)
    state = behaviour.availability(view, responses=submissions_service.response_count(db, view))
    if state != behaviour.OPEN:
        s = behaviour.settings_of(view)
        return PublicForm(
            id=view.id, name=view.name, description=view.description, type=view.type,
            theme=s.theme, availability=state, opens_at=s.opens_at, closes_at=s.closes_at,
            closed_message=s.closed_message, language=s.language,
        )
    filled = submissions_service.prefilled(view, view, prefill, code="public_forms.prefill_invalid")
    seed = behaviour.seed_from_attempt(view.id, attempt)
    seed = seed if seed is not None else behaviour.new_seed()
    order = behaviour.shuffled_order(view, seed)
    read = _serve(db, view, order=order, hidden=filled.hidden if filled else None)
    subject, missing = _subject_view(db, view, subjects.from_link(db, view, filled))
    return read.model_copy(update={
        "attempt": behaviour.attempt_token(view.id, seed) if order else None,
        "started": behaviour.started_token(view.id),
        "prefill_answers": filled.answers if filled else {},
        "subject": subject,
        "subject_missing": missing,
        "invite": None if behaviour.is_anonymous(view) else _invite_view(db, view, invite),
    })


# --- checks --------------------------------------------------------------------------


def _check_captcha(form, token: Optional[str], ip: Optional[str]) -> None:
    if not behaviour.settings_of(form).captcha or not captcha.is_enabled():
        return
    try:
        ok = captcha.verify(token, ip)
    except captcha.CaptchaUnavailable:
        raise AppError(503, "public_forms.captcha_unavailable") from None
    if not ok:
        raise AppError(422, "public_forms.captcha_failed")


def _resolve_customer(db: Session, form: Form, provided: PublicCustomer) -> Customer:
    """The form organisation's customer with this email, or a new one. An
    existing record is never changed: what was typed this time is kept on the
    submission (see submit_public). Staged, not committed."""
    existing = customers_repository.get_by_email(
        db, organisation_id=form.organisation_id, email=provided.email
    )
    if existing is not None:
        return existing
    try:
        return customers_repository.create(
            db,
            organisation_id=form.organisation_id,
            email=provided.email,
            first_name=provided.first_name,
            last_name=provided.last_name,
            phone=provided.phone,
        )
    except IntegrityError:
        # a first submission with the same email committed just before ours
        existing = customers_repository.get_by_email(
            db, organisation_id=form.organisation_id, email=provided.email
        )
        if existing is None:
            raise
        return existing


def _contact(provided: PublicCustomer) -> dict:
    return {
        "email": provided.email.strip().lower(),
        "first_name": provided.first_name.strip(),
        "last_name": provided.last_name.strip(),
        "phone": provided.phone.strip() if provided.phone else None,
    }


def _record_contact(customer: Customer) -> dict:
    return {
        "email": customer.email, "first_name": customer.first_name,
        "last_name": customer.last_name, "phone": customer.phone,
    }


def _draft_contact(provided: Optional[PublicDraftCustomer]) -> Optional[dict]:
    if provided is None:
        return None
    data = {k: (v.strip() if isinstance(v, str) else v) for k, v in provided.model_dump().items()}
    return {k: v for k, v in data.items() if v} or None


def _anonymous_key(form, device_id: Optional[str]) -> str:
    """Who an anonymous respondent is to this form: their browser's id, or a
    one-off when there is none (then nothing ties two responses together)."""
    if device_id:
        return behaviour.respondent_key(form.id, "device", device_id)
    return behaviour.respondent_key(form.id, "once", uuid.uuid4().hex)


def _order_for(view, attempt: Optional[str]) -> Optional[dict]:
    seed = behaviour.seed_from_attempt(view.id, attempt)
    return behaviour.shuffled_order(view, seed) if seed is not None else None


# --- submitting ------------------------------------------------------------------------


def submit_public(
    db: Session, *, token: str, payload: PublicSubmitRequest, ip: Optional[str] = None,
    kiosk=None, client_id: Optional[str] = None, answered_at: Optional[datetime] = None,
) -> tuple[Submission, Any]:
    """A finished response, new or from a saved draft. Returns the
    submission, the ending it earned and the live form.

    From a kiosk tablet (T2.10.18, modules.kiosks): the device's token stands
    in for the CAPTCHA, every response is about the kiosk's branch and is a
    new person's, and `answered_at` is when it was answered (it may have
    waited offline, T2.10.19). The caller has cleared link-only fields."""
    live = _get_form_for_public(db, token)
    behaviour.ensure_taking_responses(
        live, prefix="public_forms", grace=GRACE, at=answered_at,
        responses=submissions_service.response_count(db, live),
    )
    consent_accepted_at = submissions_service.ensure_consent(live, payload.consent, prefix="public_forms")
    draft = _load_draft(db, live, payload.resume_token, lock=True) if payload.resume_token else None
    # a draft is answered against the version it was started on
    form = as_answered(draft) if draft is not None else live
    anonymous = behaviour.is_anonymous(live)
    # a personal link names the customer (T2.5.7); an anonymous form ties no one
    invited = None if anonymous else assignments.invited_customer(db, live, payload.invite)
    if not anonymous and payload.customer is None and invited is None:
        raise AppError(422, "public_forms.details_required")
    if anonymous and behaviour.max_attempts(live) is not None and not payload.device_id and draft is None \
            and kiosk is None:
        raise AppError(422, "public_forms.device_required")
    if draft is None:
        # a draft passed the check when it was saved; a kiosk proves itself
        if kiosk is None:
            _check_captcha(live, payload.captcha_token, ip)
        prefill = submissions_service.prefilled(live, form, payload.prefill, code="public_forms.prefill_invalid")
    else:
        prefill = None

    # Everything that can reject the answers runs before any customer is
    # touched, and the customer and the submission are committed together:
    # a rejected submission leaves nothing behind.
    hidden = draft.hidden_fields if draft is not None else (prefill.hidden if prefill else None)
    # who and which branch it is about: the draft's, or the link's (T2.5.1)
    if kiosk is not None:
        about = subjects.Subject(None, kiosk.unit_id, subjects.KIOSK)
    elif draft is not None:
        about = subjects.Subject(draft.subject_employee_id, draft.subject_unit_id, draft.subject_source)
    else:
        about = subjects.from_link(db, live, prefill)
    path = path_of(form, payload.answers, hidden)
    answers = _prune_to_path(form, payload.answers, path)
    validate_answer_values(form, answers)
    submissions_service.check_lookup_answers(db, form, answers)
    _validate_required(form, answers, path)
    # a branch a question picked counts when nothing else says which (T2.10.10)
    about = subjects.from_answers(db, form, answers, about)
    if (about.employee_id is None and subjects.modes(live)[0] == "required") or (
        about.unit_id is None and subjects.modes(live)[1] == "required"
    ):
        raise AppError(422, "public_forms.subject_required")
    actor = PublicActor(form_id=live.id)
    if draft is not None:
        answers, files_used = submissions_service.resolve_keeping_stored(
            db, form, answers, stored=draft.answers, actor=actor, submission_id=draft.id,
        )
    else:
        answers, files_used = submissions_service.resolve_file_answers(
            db, form, answers, actor=actor, submission_id=None
        )

    customer = None
    limited = behaviour.max_attempts(live) is not None
    if anonymous:
        key = draft.respondent_key if draft is not None and draft.respondent_key else _anonymous_key(live, payload.device_id)
        if limited:
            submissions_repository.lock_respondent(db, live.id, key)
        used = submissions_repository.count_finalized_attempts(
            db, form_id=live.id, user_id=None, customer_id=None, respondent_key=key,
        )
    else:
        key = None
        customer = invited if invited is not None else _resolve_customer(db, live, payload.customer)
        if limited:
            # sent twice at once: the second one sees the first
            submissions_repository.lock_respondent(db, live.id, f"customer:{customer.id}")
        used = submissions_repository.count_finalized_attempts(
            db, form_id=live.id, user_id=None, customer_id=customer.id
        )
    try:
        submissions_service.raise_if_over_quota(live, used, prefix="public_forms")
        # sent at once, the last place goes to the first to get the form's
        # lock, taken last so the robot check and the answers' checks don't
        # hold it (T2.11.8)
        if behaviour.settings_of(live).response_limit is not None:
            behaviour.ensure_taking_responses(
                live, prefix="public_forms", grace=GRACE, at=answered_at,
                responses=submissions_service.response_count(db, live, lock=True),
            )
    except AppError:
        db.rollback()
        raise
    result = grade_path(form, answers, path)

    now = answered_at or _now()
    if draft is not None:
        submission = draft
        submission.expires_at = None
    else:
        submission = Submission(
            form_id=live.id,
            form_version_id=live.version_id,
            started_at=behaviour.started_from(live.id, payload.started, now),
            hidden_fields=(prefill.hidden or None) if prefill else None,
            question_order=_order_for(live, payload.attempt),
            kiosk_id=kiosk.id if kiosk is not None else None,
            client_id=client_id if kiosk is not None else None,
        )
        db.add(submission)
    submission.customer_id = customer.id if customer is not None else None
    submission.user_id = None
    subjects.apply(submission, about)
    # anonymous: no name, no email, nothing to tell who answered (T2.2.8).
    # A personal link: the customer's details on record.
    if customer is None:
        submission.contact = None
    elif invited is not None and payload.customer is None:
        submission.contact = _record_contact(invited)
    else:
        submission.contact = _contact(payload.customer)
    submission.respondent_key = key
    submission.consent_accepted_at = consent_accepted_at
    submission.answers = answers
    submission.status = "submitted"
    submission.attempt_number = used + 1
    submission.submitted_at = now
    db.flush()  # the event and the answer rows need the id; all are committed together
    # counted under the branch the link says it's about, if any (T2.5.1)
    record_results(db, submission, form, result, unit_id=submission.subject_unit_id)
    if customer is not None:
        assignments.mark_answered(db, form_id=live.id, customer_id=customer.id, submission=submission)
    submissions_service.attach_answer_files(db, submission, files_used, form)
    submissions_service.emit_finalized_events(db, submission, form)
    ending = behaviour.pick_ending(form, score=submission.score, last_section_id=path.last_section_id)
    if customer is not None and submission.contact:
        # a copy of the answers to the address they gave (T2.11.11); none on an anonymous form
        receipt.queue(
            db, live=live, answered=form, answers=answers, email=submission.contact.get("email"),
            name=submission.contact.get("first_name"), locale=payload.locale, submission_id=submission.id,
        )
    db.commit()
    db.refresh(submission)
    return submission, ending, live


def submit_response(db: Session, submission: Submission, ending, form) -> PublicSubmitResponse:
    until = behaviour.editable_until(form, submission)
    return PublicSubmitResponse(
        submission_id=submission.id,
        ending=forms_service.ending_read(db, form, ending),
        edit_token=behaviour.edit_token(submission) if until else None,
        editable_until=until,
    )


# --- save and continue later (T2.2.5) -------------------------------------------------


def _draft_expiry() -> datetime:
    return _now() + timedelta(days=FormsEnv.PUBLIC_DRAFT_TTL_DAYS)


def _load_by_token(
    db: Session, form, link_token: Optional[str], purpose: str, *, lock: bool = False
) -> Submission:
    """The public submission a resume or edit link names, on this form only.
    A token for another form, a forged one and a missing row all read the
    same. `lock`: the caller is about to change it."""
    code = "public_forms.draft_not_found" if purpose == "resume" else "public_forms.response_not_found"
    submission_id = behaviour.token_submission_id(link_token)
    if submission_id and lock:
        submissions_repository.lock_submission(db, submission_id)
    submission = submissions_repository.get_submission(db, submission_id) if submission_id else None
    if (
        submission is None
        or submission.form_id != form.id
        or submission.user_id is not None
        or not behaviour.token_matches(link_token, purpose, submission)
    ):
        raise AppError(404, code)
    return submission


def _load_draft(db: Session, form, resume_token: Optional[str], *, lock: bool = False) -> Submission:
    draft = _load_by_token(db, form, resume_token, "resume", lock=lock)
    if submissions_service._check_and_apply_expiry(db, draft) or draft.status == "expired":
        raise AppError(409, "public_forms.draft_expired")
    if draft.status != "in_progress":
        raise AppError(409, "public_forms.draft_finished")
    return draft


def _ensure_resume_allowed(form) -> None:
    if not behaviour.settings_of(form).allow_resume:
        raise AppError(409, "public_forms.resume_off")


def _draft_answers(form, answers: dict[str, Any]) -> dict[str, Any]:
    known = _answerable_ids(form)
    kept = {k: v for k, v in (answers or {}).items() if k in known}
    validate_answer_values(form, kept, draft=True)
    return kept


def save_draft(
    db: Session, *, token: str, payload: PublicDraftSave, ip: Optional[str] = None
) -> PublicDraftRead:
    form = _get_form_for_public(db, token)
    _ensure_resume_allowed(form)
    behaviour.ensure_taking_responses(form, prefix="public_forms", responses=submissions_service.response_count(db, form))
    _check_captcha(form, payload.captcha_token, ip)
    anonymous = behaviour.is_anonymous(form)
    # the same rule as a direct submit: without a device id, a form that limits
    # responses per person could be filled with drafts
    if anonymous and behaviour.max_attempts(form) is not None and not payload.device_id:
        raise AppError(422, "public_forms.device_required")
    prefill = submissions_service.prefilled(form, form, payload.prefill, code="public_forms.prefill_invalid")
    answers = _draft_answers(form, payload.answers)
    invited = None if anonymous else assignments.invited_customer(db, form, payload.invite)
    about = subjects.from_link(db, form, prefill)

    now = _now()
    draft = Submission(
        form_id=form.id,
        form_version_id=form.version_id,
        status="in_progress",
        attempt_number=1,
        started_at=behaviour.started_from(form.id, payload.started, now),
        expires_at=_draft_expiry(),
        answers={},
        # a personal link's draft keeps the customer's details on record, so
        # finishing it from the resume link reaches the same customer
        contact=None if anonymous else (
            _record_contact(invited) if invited is not None and payload.customer is None
            else _draft_contact(payload.customer)
        ),
        respondent_key=_anonymous_key(form, payload.device_id) if anonymous else None,
        hidden_fields=(prefill.hidden or None) if prefill else None,
        question_order=_order_for(form, payload.attempt),
        subject_employee_id=about.employee_id,
        subject_unit_id=about.unit_id,
        subject_source=about.source,
    )
    db.add(draft)
    db.flush()  # files are attached to it by id
    draft.answers, used = submissions_service.resolve_file_answers(
        db, form, answers, actor=PublicActor(form_id=form.id), submission_id=draft.id,
    )
    submissions_service.attach_answer_files(db, draft, used, form)
    db.commit()
    db.refresh(draft)
    return PublicDraftRead(resume_token=behaviour.resume_token(draft), expires_at=draft.expires_at)


def get_draft(db: Session, *, token: str, resume_token: str) -> PublicDraft:
    live = _get_form_for_public(db, token)
    _ensure_resume_allowed(live)
    draft = _load_draft(db, live, resume_token)
    # outside the form's dates there is nothing to carry on with
    behaviour.ensure_taking_responses(live, prefix="public_forms", responses=submissions_service.response_count(db, live))
    view = as_answered(draft)
    contact = draft.contact if not behaviour.is_anonymous(live) else None
    subject, missing = _subject_view(
        db, live, subjects.Subject(draft.subject_employee_id, draft.subject_unit_id, draft.subject_source),
    )
    served = _serve(db, view, order=draft.question_order, hidden=draft.hidden_fields)
    return PublicDraft(
        form=served.model_copy(update={"subject": subject, "subject_missing": missing}),
        answers=draft.answers or {},
        customer=PublicDraftCustomer(**contact) if contact else None,
        expires_at=draft.expires_at,
    )


def update_draft(
    db: Session, *, token: str, resume_token: str, payload: PublicDraftUpdate
) -> PublicDraftRead:
    """Replaces the draft's answers (and details) with these; the link stays the same."""
    live = _get_form_for_public(db, token)
    _ensure_resume_allowed(live)
    behaviour.ensure_taking_responses(live, prefix="public_forms", responses=submissions_service.response_count(db, live))
    draft = _load_draft(db, live, resume_token, lock=True)
    form = as_answered(draft)
    answers = _draft_answers(form, payload.answers)
    answers, used = submissions_service.resolve_keeping_stored(
        db, form, answers, stored=draft.answers, actor=PublicActor(form_id=live.id), submission_id=draft.id,
    )
    submissions_service.attach_answer_files(db, draft, used, form)
    draft.answers = answers
    # details not sent stay as saved (a personal link's draft has the record's)
    if not behaviour.is_anonymous(live) and payload.customer is not None:
        draft.contact = _draft_contact(payload.customer)
    draft.expires_at = _draft_expiry()
    db.commit()
    return PublicDraftRead(resume_token=resume_token, expires_at=draft.expires_at)


# --- changing a submitted response (T2.2.11) ------------------------------------------


def _load_editable(db: Session, form, edit_link: str, *, lock: bool = False) -> Submission:
    submission = _load_by_token(db, form, edit_link, "edit", lock=lock)
    if submission.status not in ("submitted", "late") or behaviour.editable_until(submission.form, submission) is None:
        raise AppError(409, "submissions.not_editable")
    if not behaviour.can_edit(submission.form, submission):
        raise AppError(409, "submissions.edit_window_over")
    return submission


def get_response(db: Session, *, token: str, edit_token: str) -> PublicResponse:
    live = _get_form_for_public(db, token)
    submission = _load_editable(db, live, edit_token)
    return PublicResponse(
        form=_serve(db, as_answered(submission), order=submission.question_order, hidden=submission.hidden_fields),
        answers=submission.answers or {},
        editable_until=behaviour.editable_until(submission.form, submission),
    )


def edit_response(db: Session, *, token: str, edit_token: str, payload: PublicEditRequest) -> PublicSubmitResponse:
    live = _get_form_for_public(db, token)
    submission = _load_editable(db, live, edit_token, lock=True)
    submissions_service.apply_edit(db, submission, payload.answers, actor=PublicActor(form_id=live.id))
    db.commit()
    db.refresh(submission)
    return submit_response(db, submission, submissions_service.ending_for(submission), live)


# --- uploads --------------------------------------------------------------------------


def start_upload(db: Session, *, token: str, payload):
    """A respondent's file for one of the form's file questions."""
    from modules.files import controller as files_controller

    form = _get_form_for_public(db, token)
    behaviour.ensure_taking_responses(
        form, prefix="public_forms", grace=GRACE, responses=submissions_service.response_count(db, form),
    )
    return files_controller.start_public_upload(db, form.id, payload)


def lookup_options(db: Session, *, token: str, field_id: int, search: str, country, locale: str, codes=None):
    """A picker's options, for a form open to the public: its published
    versions' questions only (a respondent's draft or edit may be on an
    older one)."""
    from modules.forms import service as forms_service

    form = _get_form_for_public(db, token)
    field = forms_service.find_published_field(db, form, field_id, include_draft=False)
    if field is None:
        raise AppError(404, "forms.lookup_not_found")
    return forms_service.field_lookup_options(
        db, field, form.organisation_id, search=search, country=country, locale=locale, codes=codes,
    )


def question_limits(db: Session, *, token: str, field_id: int):
    from modules.files import controller as files_controller

    form = _get_form_for_public(db, token)
    return files_controller.public_question_limits(db, form_id=form.id, field_id=field_id)


def complete_upload(db: Session, *, token: str, file_id: int, file_token: str):
    from modules.files import controller as files_controller
    from modules.files.service import PublicActor

    form = _get_form_for_public(db, token)
    return files_controller.complete_upload(db, file_id, PublicActor(form_id=form.id, token=file_token))
