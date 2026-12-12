from datetime import datetime
from typing import Literal, Optional

from common.dto import CleanStr
from fastapi import APIRouter, Depends, Query, Request, Response, status

from common import i18n
from pydantic import ValidationError
from sqlalchemy.orm import Session

from common.dto import Page
from common.errors import AppError
from common.rate_limit import enforce
from db import get_db
from modules.auth.dto import Principal
from modules.auth.route import current_principal
from modules.results.dto import ResultsFilters

from . import controller
from .dto import (
    BulkGrading,
    BulkGradingResponse,
    GradingUpdate,
    REVIEW_FILTERS,
    ReviewUpdate,
    RespondentForm,
    SubmissionDetail,
    SubmissionDraftUpdate,
    SubmissionEdit,
    SubmissionFinalize,
    SubmissionRead,
    SubmissionStartRequest,
    SubjectOption,
)


router = APIRouter(prefix="/submissions", tags=["submissions"])


def _parse_status_in(status_in: Optional[str]) -> Optional[list[str]]:
    if not status_in:
        return None
    parts = [p.strip() for p in status_in.split(",") if p.strip()]
    allowed = {"in_progress", "submitted", "late", "expired"}
    return [p for p in parts if p in allowed] or None


def _parse_review_in(review_in: Optional[str]) -> Optional[list[str]]:
    if not review_in:
        return None
    parts = [p.strip() for p in review_in.split(",") if p.strip()]
    return [p for p in parts if p in REVIEW_FILTERS] or None


def _list_filters(
    unit_id: Optional[int] = Query(default=None, description="with the units under it"),
    branch_id: Optional[int] = Query(default=None),
    subject_employee_id: Optional[int] = Query(default=None),
    submitted_from: Optional[datetime] = Query(default=None),
    submitted_to: Optional[datetime] = Query(default=None),
    min_score: Optional[float] = Query(default=None, ge=0, le=100),
    max_score: Optional[float] = Query(default=None, ge=0, le=100),
) -> Optional[ResultsFilters]:
    """The results filters, for the submissions list (T2.7.4)."""
    given = (unit_id, branch_id, subject_employee_id, submitted_from, submitted_to, min_score, max_score)
    if all(v is None for v in given):
        return None
    try:
        return ResultsFilters(
            unit_ids=[unit_id] if unit_id is not None else None, include_sub_units=True,
            branch_ids=[branch_id] if branch_id is not None else None,
            subject_employee_ids=[subject_employee_id] if subject_employee_id is not None else None,
            submitted_from=submitted_from, submitted_to=submitted_to,
            min_score=min_score, max_score=max_score,
        )
    except ValidationError:
        raise AppError(422, "results.invalid_filters") from None


@router.get("", response_model=Page[SubmissionRead])
def list_submissions(
    form_id: Optional[int] = Query(default=None),
    mine_only: bool = Query(default=False),
    status_in: Optional[str] = Query(default=None, description="Comma-separated statuses"),
    review_in: Optional[str] = Query(
        default=None, description="Comma-separated reviews: none, in_review, approved, rejected, overdue (T2.10.13)",
    ),
    submitter_search: Optional[CleanStr] = Query(default=None, max_length=100),
    filters: Optional[ResultsFilters] = Depends(_list_filters),
    sort_by: str = Query(default="started_at"),
    sort_dir: str = Query(default="desc"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db),
    principal: Principal = Depends(current_principal),
):
    return controller.list_submissions(
        db,
        principal=principal,
        form_id=form_id,
        mine_only=mine_only,
        status_in=_parse_status_in(status_in),
        submitter_search=submitter_search,
        filters=filters,
        review_in=_parse_review_in(review_in),
        sort_by=sort_by,
        sort_dir=sort_dir,
        limit=limit,
        offset=offset,
    )


@router.get("/mine", response_model=Page[SubmissionRead])
def list_my_submissions(
    form_id: Optional[int] = Query(default=None),
    status_in: Optional[str] = Query(default=None),
    sort_by: str = Query(default="started_at"),
    sort_dir: str = Query(default="desc"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db),
    principal: Principal = Depends(current_principal),
):
    return controller.list_submissions(
        db,
        principal=principal,
        form_id=form_id,
        mine_only=True,
        status_in=_parse_status_in(status_in),
        submitter_search=None,
        sort_by=sort_by,
        sort_dir=sort_dir,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/start", response_model=SubmissionRead, status_code=status.HTTP_201_CREATED
)
def start_submission(
    payload: SubmissionStartRequest,
    db: Session = Depends(get_db),
    principal: Principal = Depends(current_principal),
):
    return controller.start_submission(db, payload, principal)


@router.patch("/{submission_id}/draft", response_model=SubmissionRead)
def save_draft(
    submission_id: int,
    payload: SubmissionDraftUpdate,
    db: Session = Depends(get_db),
    principal: Principal = Depends(current_principal),
):
    return controller.save_draft(db, submission_id, payload, principal)


@router.get("/{submission_id}/subject-options", response_model=list[SubjectOption])
def subject_options(
    submission_id: int,
    kind: Literal["employee", "unit"] = Query(),
    search: Optional[CleanStr] = Query(default=None, max_length=100),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    principal: Principal = Depends(current_principal),
):
    """Who or which branch the caller's draft may be about (T2.5.1), when its
    form asks: active employees or units of the form's organisation."""
    return controller.subject_options(db, submission_id, principal, kind=kind, search=search, limit=limit)


@router.post("/{submission_id}/submit", response_model=SubmissionRead)
def submit_submission(
    submission_id: int,
    payload: SubmissionFinalize,
    db: Session = Depends(get_db),
    principal: Principal = Depends(current_principal),
):
    return controller.submit_submission(db, submission_id, payload, principal)


@router.post("/{submission_id}/edit", response_model=SubmissionRead)
def edit_submission(
    submission_id: int,
    payload: SubmissionEdit,
    db: Session = Depends(get_db),
    principal: Principal = Depends(current_principal),
):
    """Changes a submitted response, within the form's edit window (T2.2.11)."""
    return controller.edit_submission(db, submission_id, payload, principal)


@router.put("/{submission_id}/review", response_model=SubmissionRead)
def change_review(
    submission_id: int,
    payload: ReviewUpdate,
    db: Session = Depends(get_db),
    principal: Principal = Depends(current_principal),
):
    """Moves a finished response's review on: in review, approved, rejected
    (with a reason), reopened; who reviews it and by when (T2.10.13). The
    form's reviewers only, like grading."""
    return controller.change_review(db, submission_id, payload, principal)


@router.post("/grading/bulk", response_model=BulkGradingResponse)
def bulk_grade(
    payload: BulkGrading,
    request: Request,
    db: Session = Depends(get_db),
    principal: Principal = Depends(current_principal),
):
    """Marks several responses at once (T2.11.16), each like grading by hand.
    A response of another organisation refuses the whole request (404)."""
    enforce(f"bulk-grade:{getattr(principal, 'id', 0)}", 30, 60)
    return controller.bulk_grade(db, payload, principal, i18n.request_locale(request))


@router.put("/{submission_id}/grading", response_model=SubmissionDetail)
def grade_submission(
    submission_id: int,
    payload: GradingUpdate,
    request: Request,
    db: Session = Depends(get_db),
    principal: Principal = Depends(current_principal),
):
    """Replaces the graders' points, comments and score override (T2.4.6).
    The form's reviewers only (its creator, or submissions:read), like reveal."""
    return controller.grade_submission(db, submission_id, payload, principal, i18n.request_locale(request))


@router.post("/{submission_id}/reveal", response_model=SubmissionRead)
def reveal_submission(
    submission_id: int,
    db: Session = Depends(get_db),
    principal: Principal = Depends(current_principal),
):
    return controller.reveal_submission(db, submission_id, principal)


@router.get("/{submission_id}/detail", response_model=SubmissionDetail)
def get_submission_detail(
    submission_id: int,
    request: Request,
    db: Session = Depends(get_db),
    principal: Principal = Depends(current_principal),
):
    return controller.get_submission_detail(db, submission_id, principal, i18n.request_locale(request))


@router.get("/{submission_id}/form", response_model=RespondentForm)
def get_respondent_form(
    submission_id: int,
    db: Session = Depends(get_db),
    principal: Principal = Depends(current_principal),
):
    return controller.get_respondent_form(db, submission_id, principal)


@router.get("/{submission_id}", response_model=SubmissionRead)
def get_submission(
    submission_id: int,
    db: Session = Depends(get_db),
    principal: Principal = Depends(current_principal),
):
    return controller.get_submission(db, submission_id, principal)


@router.delete("/{submission_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_submission(
    submission_id: int,
    db: Session = Depends(get_db),
    principal: Principal = Depends(current_principal),
):
    controller.delete_submission(db, submission_id, principal)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
