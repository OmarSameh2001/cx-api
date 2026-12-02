from typing import Optional

from sqlalchemy.orm import Session

from common.dto import Page
from modules.auth.dto import Principal

from modules.forms import behaviour, logic
from modules.forms import service as forms_service
from modules.forms.service import as_answered
from modules.results.dto import ResultsFilters

from . import service
from .dto import (
    RespondentForm,
    SubmissionDetail,
    EndingRead,
    GradingUpdate,
    SubmissionDraftUpdate,
    SubmissionEdit,
    SubmissionFinalize,
    SubmissionRead,
    SubmissionStartRequest,
    SubjectOption,
)


def list_submissions(
    db: Session,
    *,
    principal: Principal,
    form_id: Optional[int],
    mine_only: bool,
    status_in: Optional[list[str]],
    submitter_search: Optional[str],
    sort_by: str,
    sort_dir: str,
    limit: int,
    offset: int,
    filters: Optional[ResultsFilters] = None,
) -> Page[SubmissionRead]:
    items, total = service.list_submissions(
        db,
        principal=principal,
        form_id=form_id,
        mine_only=mine_only,
        status_in=status_in,
        submitter_search=submitter_search,
        sort_by=sort_by,
        sort_dir=sort_dir,
        limit=limit,
        offset=offset,
        filters=filters,
    )
    return Page(
        items=[service.serialize_read(i, principal=principal) for i in items],
        total=total,
        limit=limit,
        offset=offset,
    )


def get_submission(
    db: Session, submission_id: int, principal: Principal
) -> SubmissionRead:
    submission = service.get_submission(
        db, submission_id=submission_id, principal=principal
    )
    return service.serialize_read(submission, principal=principal)


def get_submission_detail(
    db: Session, submission_id: int, principal: Principal
) -> SubmissionDetail:
    submission = service.get_submission(
        db, submission_id=submission_id, principal=principal
    )
    detail = service.serialize_detail(submission, principal=principal)
    if detail.fields and detail.fields[0].question is not None and submission.form is not None:
        # questions are shown (revealed): so are their pictures
        detail.media = forms_service.media_for(db, as_answered(submission), with_theme=False)
    return detail


def get_respondent_form(
    db: Session, submission_id: int, principal: Principal
) -> RespondentForm:
    form, submission = service.get_respondent_form(
        db, submission_id=submission_id, principal=principal
    )
    read = logic.for_respondent(RespondentForm.model_validate(form), form, submission.hidden_fields)
    behaviour.apply_order(read.fields, submission.question_order)
    settings = behaviour.settings_of(form)
    window = behaviour.edit_window(form)
    return read.model_copy(update={
        "media": forms_service.media_for(db, form),
        "show_progress": settings.show_progress,
        "anonymous": behaviour.is_anonymous(form),
        "subject": service.respondent_subject(submission),
        "answers": submission.answers or {},
        "edit_window_minutes": int(window.total_seconds() // 60) if window else None,
    })


def subject_options(
    db: Session, submission_id: int, principal: Principal, *, kind: str, search: Optional[str], limit: int,
) -> list[SubjectOption]:
    rows = service.subject_options(
        db, submission_id=submission_id, principal=principal, kind=kind, search=search, limit=limit,
    )
    return [SubjectOption(**r) for r in rows]


def start_submission(
    db: Session, payload: SubmissionStartRequest, principal: Principal
) -> SubmissionRead:
    submission = service.start_submission(
        db, form_id=payload.form_id, principal=principal, prefill=payload.prefill,
        subject_employee_id=payload.subject_employee_id, subject_unit_id=payload.subject_unit_id,
    )
    return service.serialize_read(submission, principal=principal)


def save_draft(
    db: Session,
    submission_id: int,
    payload: SubmissionDraftUpdate,
    principal: Principal,
) -> SubmissionRead:
    submission = service.save_draft(
        db,
        submission_id=submission_id,
        answers=payload.answers,
        principal=principal,
        subject=payload.subject if "subject" in payload.model_fields_set else None,
    )
    return service.serialize_read(submission, principal=principal)


def submit_submission(
    db: Session,
    submission_id: int,
    payload: SubmissionFinalize,
    principal: Principal,
) -> SubmissionRead:
    submission = service.submit_submission(
        db,
        submission_id=submission_id,
        answers=payload.answers,
        principal=principal,
    )
    read = service.serialize_read(submission, principal=principal)
    ending = service.ending_for(submission)
    read.ending = EndingRead.model_validate(ending) if ending else None
    return read


def edit_submission(
    db: Session, submission_id: int, payload: SubmissionEdit, principal: Principal
) -> SubmissionRead:
    submission = service.edit_submission(
        db, submission_id=submission_id, answers=payload.answers, principal=principal
    )
    return service.serialize_read(submission, principal=principal)


def grade_submission(
    db: Session, submission_id: int, payload: GradingUpdate, principal: Principal
) -> SubmissionDetail:
    submission = service.grade_by_hand(
        db, submission_id=submission_id, payload=payload, principal=principal
    )
    return get_submission_detail(db, submission.id, principal)


def reveal_submission(
    db: Session, submission_id: int, principal: Principal
) -> SubmissionRead:
    submission = service.reveal_submission(
        db, submission_id=submission_id, principal=principal
    )
    return service.serialize_read(submission, principal=principal)


def delete_submission(
    db: Session, submission_id: int, principal: Principal
) -> None:
    service.delete_submission(
        db, submission_id=submission_id, principal=principal
    )
