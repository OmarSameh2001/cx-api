"""Data retention (T2.10.24).

An organisation may set a period (retention_days) and what happens to a
response once it is older (retention_action):

- delete: the response, its results rows, its uploaded files and the messages
  about it go. A customer left with no response goes too.
- either way, what its workflows wrote into data tables goes
  (workflows/table_erasure.py).
- anonymise: the response stays for statistics, but who answered (customer,
  contact details, respondent key, prefilled values) and everything written
  or uploaded (text, email, phone and file answers, graders' comments, the
  reason for a rejection, what its workflows copied and the messages about
  it) is taken out. Choices, numbers, scores and dates stay. A customer left with no response is anonymised.

The events of a response (event_outbox) go once they are handled or given up
on: the daily job removes them for every organisation, also after an erasure.

The audit log is never touched: it is the legal record that this was done
(one entry per run and organisation, counts only, no personal data).

Customers can also ask for what is held about them (export) or for it to be
erased. Both are for the organisation's admin and are logged.

Every query is limited to the organisation from the token (the job takes it
from the organisation being processed), never from client input.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from loguru import logger
from sqlalchemy.orm import Session

from common.db_scope import organisation_scope
from common.errors import AppError
from config import RetentionEnv
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.customers.model import Customer
from modules.dashboards import cache as dashboard_answers
from modules.dashboards import snapshots as dashboard_snapshots
from modules.forms.dto import split_choices
from modules.forms.service import as_answered
from modules.organisations.model import Organisation

from . import repository
from .dto import (
    CustomerEraseResult, CustomerExport, RetentionAction, RetentionRunResult, RetentionSettings,
)

# answers that hold what a person wrote, said about themselves or uploaded
PERSONAL_TYPES = frozenset({"text", "long_text", "email", "phone_number", "file"})
ANONYMISED_EMAIL_SUFFIX = "@anonymised.invalid"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_admin(viewer: EmployeePrincipal) -> None:
    if not (viewer.is_admin or viewer.is_platform_admin):
        raise AppError(403, "retention.admin_only")


def _own_organisation(db: Session, viewer: EmployeePrincipal) -> Organisation:
    org = repository.get_organisation(db, organisation_id=viewer.organisation_id)
    if org is None:
        raise AppError(404, "organisations.not_found")
    return org


# --- settings ------------------------------------------------------------------


def get_settings(db: Session, *, viewer: EmployeePrincipal) -> RetentionSettings:
    _ensure_admin(viewer)
    return RetentionSettings.model_validate(_own_organisation(db, viewer))


def update_settings(db: Session, *, viewer: EmployeePrincipal, payload: RetentionSettings) -> RetentionSettings:
    _ensure_admin(viewer)
    org = _own_organisation(db, viewer)
    before = audit.snapshot(org)
    org.retention_days = payload.retention_days
    org.retention_action = payload.retention_action
    db.flush()
    audit.record_changes(db, org, before, action="organisation.retention_changed")
    db.commit()
    return RetentionSettings.model_validate(org)


# --- one response ----------------------------------------------------------------


def _personal_field_ids(submission, cache: dict) -> set[str]:
    """The response's answers that are personal, by field id (as the answers
    JSON keys them), read from the version it was answered on."""
    key = submission.form_version_id or ("form", submission.form_id)
    if key not in cache:
        cache[key] = {str(f.id) for f in as_answered(submission).fields if f.type in PERSONAL_TYPES}
    return cache[key]


_CHOICE_TYPES = frozenset({"single_choice", "multi_choice", "image_choice", "dropdown"})


def _choice_fields(submission, cache: dict) -> dict[str, Any]:
    """The response's choice questions, by field id: their "Other" text is
    whatever the respondent typed, so it is personal too."""
    key = ("choice", submission.form_version_id or ("form", submission.form_id))
    if key not in cache:
        cache[key] = {str(f.id): f for f in as_answered(submission).fields if f.type in _CHOICE_TYPES}
    return cache[key]


def _without_other(field, value: Any) -> tuple[Any, bool]:
    """A choice answer with the respondent's own "Other" text taken out (None
    when nothing else is left), and whether anything was."""
    known = {o.strip() for o in field.options or []}
    if isinstance(value, str):
        if field.type == "multi_choice":
            parts = split_choices(value, field.options)
            kept = [p for p in parts if p.strip() in known]
            return (kept or None), len(kept) != len(parts)
        return (value, False) if value.strip() in known else (None, True)
    if isinstance(value, list):
        kept = [p for p in value if isinstance(p, str) and p.strip() in known]
        return (kept or None), len(kept) != len(value)
    return value, False


def _clean_grading(grading: Optional[dict]) -> Optional[dict]:
    if not grading:
        return grading
    out = dict(grading)
    questions = {}
    for fid, entry in (grading.get("questions") or {}).items():
        questions[fid] = {k: v for k, v in (entry or {}).items() if k not in ("comment", "by")}
    if "questions" in grading:
        out["questions"] = questions
    override = grading.get("override")
    if override:
        out["override"] = {k: v for k, v in override.items() if k not in ("reason", "by")}
    return out


def _anonymise(db: Session, organisation_id: int, submissions: list, now: datetime) -> None:
    from modules.files import service as files
    from modules.workflows import table_erasure

    cache: dict = {}
    for s in submissions:
        personal = _personal_field_ids(s, cache)
        if s.answers:
            s.answers = {k: v for k, v in s.answers.items() if str(k) not in personal}
            # free text typed into "Other" on a choice question
            choices = _choice_fields(s, cache)
            for k, field in choices.items():
                if k not in s.answers:
                    continue
                kept, changed = _without_other(field, s.answers[k])
                if not changed:
                    continue
                answers = dict(s.answers)
                if kept is None:
                    del answers[k]
                else:
                    answers[k] = kept
                s.answers = answers
                repository.set_choice_value(
                    db, organisation_id=organisation_id, submission_id=s.id, field_id=field.id, kept=kept,
                )
        s.customer_id = None
        s.contact = None
        s.respondent_key = None
        s.hidden_fields = None
        s.review_reason = None
        s.grading = _clean_grading(s.grading)
        s.anonymised_at = now
    ids = [s.id for s in submissions]
    repository.delete_values(db, organisation_id=organisation_id, submission_ids=ids, question_types=set(PERSONAL_TYPES))
    files.delete_attached(db, attached_type="submission", attached_ids=ids)
    db.flush()
    # after the responses are written, so locked: a workflow's step takes the
    # response first and its instance second too. The rows they wrote first:
    # the next takes away which form steps they answered
    table_erasure.erase(db, organisation_id=organisation_id, submission_ids=ids)
    repository.clear_workflow_data(db, organisation_id=organisation_id, submission_ids=ids)
    repository.delete_workflow_messages(db, organisation_id=organisation_id, submission_ids=ids)
    db.flush()


def _delete(db: Session, organisation_id: int, ids: list[int]) -> None:
    from modules.files import service as files
    from modules.workflows import table_erasure

    # before them: what they wrote is known by their workflows, which go with them
    table_erasure.erase(db, organisation_id=organisation_id, submission_ids=ids)
    files.delete_attached(db, attached_type="submission", attached_ids=ids)
    repository.delete_submissions(db, organisation_id=organisation_id, ids=ids)
    # after them: a workflow's step that was still writing one has been waited for
    repository.delete_workflow_messages(db, organisation_id=organisation_id, submission_ids=ids)


def _settle_customers(
    db: Session, organisation_id: int, customer_ids: set[int], action: RetentionAction, result: RetentionRunResult
) -> None:
    """Customers whose last response has just gone: delete or anonymise them,
    with their form assignments and queued messages."""
    for customer in repository.customers_without_responses(
        db, organisation_id=organisation_id, customer_ids=customer_ids
    ):
        if customer.email.endswith(ANONYMISED_EMAIL_SUFFIX) and action == "anonymise":
            continue
        repository.delete_assignments(db, organisation_id=organisation_id, customer_id=customer.id)
        repository.delete_deliveries_to(
            db, organisation_id=organisation_id, addresses=[customer.email, customer.phone or ""]
        )
        if action == "delete":
            db.delete(customer)
            result.customers_deleted += 1
        else:
            _blank_customer(customer)
            result.customers_anonymised += 1
    db.flush()


def _blank_customer(customer: Customer) -> None:
    customer.first_name = "Anonymised"
    customer.last_name = "Customer"
    customer.email = f"erased-{customer.id}{ANONYMISED_EMAIL_SUFFIX}"
    customer.phone = None
    customer.dob = None
    customer.gender = None
    customer.profile_picture = None
    customer.external_id = None


def _process(
    db: Session, organisation_id: int, ids: list[int], action: RetentionAction, result: RetentionRunResult
) -> None:
    """Deletes or anonymises these responses of the organisation, then the
    customers left without any. No commit."""
    customer_ids = repository.customer_ids_of(db, organisation_id=organisation_id, ids=ids)
    if action == "delete":
        _delete(db, organisation_id, ids)
        result.responses_deleted += len(ids)
    else:
        rows = repository.load_submissions(db, organisation_id=organisation_id, ids=ids)
        _anonymise(db, organisation_id, rows, _now())
        result.responses_anonymised += len(rows)
    _settle_customers(db, organisation_id, customer_ids, action, result)


# --- the daily job ---------------------------------------------------------------


def apply_for_organisation(db: Session, organisation_id: int, *, now: Optional[datetime] = None) -> RetentionRunResult:
    """One run for one organisation: old responses in batches, one commit per
    batch, one audit entry at the end. Safe to repeat."""
    result = RetentionRunResult()
    org = repository.get_organisation(db, organisation_id=organisation_id)
    if org is None or not org.retention_days:
        return result
    action: RetentionAction = org.retention_action  # type: ignore[assignment]
    cutoff = (now or _now()) - timedelta(days=org.retention_days)
    for _ in range(RetentionEnv.RETENTION_MAX_BATCHES):
        ids = repository.due_submission_ids(
            db, organisation_id=organisation_id, cutoff=cutoff,
            only_not_anonymised=action == "anonymise", limit=RetentionEnv.RETENTION_BATCH_SIZE,
        )
        if not ids:
            break
        _process(db, organisation_id, ids, action, result)
        dashboard_snapshots.forget(db, organisation_id, older_than=cutoff)
        db.commit()
        dashboard_answers.clear(organisation_id)  # none that counts them is kept
        dashboard_snapshots.forget(db, organisation_id, older_than=cutoff)
        db.commit()
    if any(result.model_dump().values()):
        audit.record(
            db, "retention.applied", entity_type="organisation", entity_id=organisation_id,
            organisation_id=organisation_id, actor_id=None, ip=None,
            data={"action": action, "retention_days": org.retention_days, **result.model_dump()},
        )
        db.commit()
    return result


def apply_retention(db: Session) -> dict[str, Any]:
    """The job: every organisation that set a period. One organisation failing
    never stops the others; the job fails afterwards so it is retried."""
    totals: dict[str, int] = {}
    failed: list[int] = []
    for organisation_id in repository.organisation_ids_with_retention(db):
        try:
            with organisation_scope(db, organisation_id):
                result = apply_for_organisation(db, organisation_id)
        except Exception as exc:
            db.rollback()
            failed.append(organisation_id)
            logger.error("retention: organisation {} failed: {!r}", organisation_id, exc)
            continue
        for key, value in result.model_dump().items():
            totals[key] = totals.get(key, 0) + value
    # also those of customers erased on request, whatever the organisation's period
    totals["events_deleted"] = repository.delete_events_of_removed_responses(db)
    db.commit()
    if failed:
        raise RuntimeError(f"retention failed for organisations {failed}")
    return totals


# --- one customer ----------------------------------------------------------------


def _ensure_customer(db: Session, viewer: EmployeePrincipal, customer_id: int) -> Customer:
    """The caller's organisation's customer; another's is a 404."""
    customer = repository.get_customer(db, organisation_id=viewer.organisation_id, customer_id=customer_id)
    if customer is None:
        raise AppError(404, "customers.not_found")
    return customer


def export_customer(db: Session, *, viewer: EmployeePrincipal, customer_id: int) -> CustomerExport:
    _ensure_admin(viewer)
    customer = _ensure_customer(db, viewer, customer_id)
    org_id = viewer.organisation_id
    ids = repository.customer_submission_ids(db, organisation_id=org_id, customer_id=customer.id)
    submissions = repository.load_submissions(db, organisation_id=org_id, ids=ids)
    files_by_submission: dict[int, list[dict]] = {}
    for f in repository.files_of_submissions(db, organisation_id=org_id, submission_ids=ids):
        files_by_submission.setdefault(f.attached_id, []).append(
            {"id": f.id, "name": f.name, "content_type": f.content_type, "size": f.size}
        )
    responses = []
    for s in submissions:
        questions = {str(f.id): f for f in as_answered(s).fields}
        answers = [
            {
                "field_id": key,
                "question": getattr(questions.get(str(key)), "question", None),
                "type": getattr(questions.get(str(key)), "type", None),
                "answer": value,
            }
            for key, value in (s.answers or {}).items()
        ]
        responses.append({
            "id": s.id, "form_id": s.form_id, "form": s.form.name if s.form else None,
            "status": s.status, "started_at": s.started_at, "submitted_at": s.submitted_at,
            "score": s.score, "contact": s.contact, "answers": answers, "grading": s.grading,
            "review_status": s.review_status, "review_reason": s.review_reason,
            "files": files_by_submission.get(s.id, []),
        })
    assignments = [
        {
            "form_id": a.form_id, "assigned_at": a.assigned_at, "due_at": a.due_at,
            "answered_at": a.answered_at, "opened_at": a.opened_at, "submission_id": a.submission_id,
        }
        for a in repository.assignments_of(db, organisation_id=org_id, customer_id=customer.id)
    ]
    audit.record(db, "customer.exported", entity_type="customer", entity_id=customer.id, data={"responses": len(responses)})
    db.commit()
    return CustomerExport(
        exported_at=_now(),
        customer={
            "id": customer.id, "external_id": customer.external_id, "first_name": customer.first_name,
            "last_name": customer.last_name, "email": customer.email, "phone": customer.phone,
            "dob": customer.dob, "gender": customer.gender,
        },
        responses=responses, form_assignments=assignments,
    )


def erase_customer(
    db: Session, *, viewer: EmployeePrincipal, customer_id: int, mode: Optional[RetentionAction]
) -> CustomerEraseResult:
    """Erases a customer's data on request: all their responses and their
    record, by deleting or anonymising (default: the organisation's setting)."""
    _ensure_admin(viewer)
    customer = _ensure_customer(db, viewer, customer_id)
    org = _own_organisation(db, viewer)
    action: RetentionAction = mode or org.retention_action  # type: ignore[assignment]
    result = RetentionRunResult()
    ids = repository.customer_submission_ids(db, organisation_id=org.id, customer_id=customer.id)
    if ids:
        _process(db, org.id, ids, action, result)
    else:
        _settle_customers(db, org.id, {customer.id}, action, result)
    dashboard_snapshots.forget(db, org.id)
    audit.record(
        db, "customer.erased", entity_type="customer", entity_id=customer_id,
        data={"mode": action, **result.model_dump()},
    )
    db.commit()
    dashboard_answers.clear(org.id)
    dashboard_snapshots.forget(db, org.id)
    db.commit()
    return CustomerEraseResult(mode=action, **result.model_dump())
