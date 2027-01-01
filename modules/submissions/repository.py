import zlib
from datetime import datetime
from typing import Any, Optional, Sequence

from sqlalchemy import String, and_, cast, func, or_, select, update
from sqlalchemy.dialects.postgresql import JSONPATH
from sqlalchemy.orm import Session, defer, selectinload

from modules.customers.model import Customer
from modules.employees.model import Employee
from modules.forms.model import Form

from .model import Submission


def get_submission(db: Session, submission_id: int) -> Optional[Submission]:
    stmt = (
        select(Submission)
        .where(Submission.id == submission_id)
        .options(
            selectinload(Submission.form).selectinload(Form.fields),
            selectinload(Submission.form_version),
            selectinload(Submission.employee),
            selectinload(Submission.customer),
        )
    )
    return db.execute(stmt).scalar_one_or_none()


def lock_submission(db: Session, submission_id: int) -> None:
    """Holds the submission until the transaction ends, so two requests about
    it take turns: a second submit, or an autosave crossing one. Call it
    before loading the submission."""
    db.execute(select(Submission.id).where(Submission.id == submission_id).with_for_update())


def lock_status(db: Session, submission_id: int) -> Optional[str]:
    """Holds it until the transaction ends, as lock_submission, and says how it
    stands now, whatever was loaded before."""
    stmt = select(Submission.status).where(Submission.id == submission_id)
    return db.execute(stmt.with_for_update()).scalar_one_or_none()


def count_responses(db: Session, form_id: int) -> int:
    """The form's finished responses, whoever gave them (a response limit counts these)."""
    stmt = select(func.count()).select_from(Submission).where(
        Submission.form_id == form_id, Submission.status.in_(("submitted", "late")),
    )
    return db.execute(stmt).scalar_one()


def lock_respondent(db: Session, form_id: int, who: str) -> None:
    """Holds one respondent's place on one form until the transaction ends,
    so counting their attempts and adding one can't cross with another tab."""
    db.execute(select(func.pg_advisory_xact_lock(form_id, zlib.crc32(who.encode()) - 2**31)))


def sender_may_be_told() -> Any:
    """Its form isn't anonymous now (behaviour.is_anonymous, in SQL). For what
    finds responses by who sent them: finding one would say it."""
    flag = func.coalesce(func.lower(cast(Form.settings["anonymous"].as_string(), String)), "false")
    return Submission.form_id.not_in(select(Form.id).where(Form.type == "questionnaire", flag.in_(("true", "1"))))


def kept_from_subject(
    employee_id: int, organisation_id: int, *, every_form: bool, conditions: Sequence[Any],
) -> Any:
    """The ids of the responses about this employee that they must not find
    out about, as a query (submissions.service.is_kept_from_subject): not sent by them,
    and not theirs to review. `every_form`: they review any form's, within
    `conditions` (service.reviewer_conditions); else only their own forms'."""
    about = (Submission.organisation_id == organisation_id, Submission.subject_employee_id == employee_id)
    reviews = conditions if every_form else (Form.created_by == employee_id,)
    # correlate(None): it stands inside queries that read submissions themselves
    reviewed = select(Submission.id).join(Form, Form.id == Submission.form_id).where(*about, *reviews).correlate(None)
    return (
        select(Submission.id)
        .where(*about, Submission.user_id.is_distinct_from(employee_id), Submission.id.not_in(reviewed))
        .correlate(None)
    )


def _apply_filters(
    stmt,
    *,
    form_id,
    customer_id,
    user_id,
    organisation_id,
    status_in,
    submitter_search=None,
    form_created_by=None,
    conditions=(),
):
    if conditions:
        stmt = stmt.where(*conditions)
    if form_id is not None:
        stmt = stmt.where(Submission.form_id == form_id)
    if customer_id is not None:
        stmt = stmt.where(Submission.customer_id == customer_id)
    if user_id is not None:
        stmt = stmt.where(Submission.user_id == user_id)
    if organisation_id is not None:
        stmt = stmt.join(Form, Submission.form_id == Form.id).where(
            Form.organisation_id == organisation_id
        )
        if form_created_by is not None:
            stmt = stmt.where(Form.created_by == form_created_by)
    if status_in:
        stmt = stmt.where(Submission.status.in_(status_in))
    if submitter_search:
        pattern = f"%{submitter_search}%"
        stmt = (
            stmt
            .outerjoin(Employee, Submission.user_id == Employee.id)
            .outerjoin(Customer, Submission.customer_id == Customer.id)
            .where(
                sender_may_be_told(),
                or_(
                    Employee.username.ilike(pattern),
                    Employee.first_name.ilike(pattern),
                    Employee.last_name.ilike(pattern),
                    Customer.first_name.ilike(pattern),
                    Customer.last_name.ilike(pattern),
                    Customer.email.ilike(pattern),
                    # the details given with this response are what the list shows
                    func.concat_ws(
                        " ", Submission.contact["first_name"].as_string(),
                        Submission.contact["last_name"].as_string(),
                    ).ilike(pattern),
                    Submission.contact["email"].as_string().ilike(pattern),
                    func.concat_ws(" ", Employee.first_name, Employee.last_name).ilike(pattern),
                )
            )
        )
    return stmt


_SORT_COLUMNS = {
    "id": Submission.id,
    "started_at": Submission.started_at,
    "submitted_at": Submission.submitted_at,
    "score": Submission.score,
    "status": Submission.status,
    "attempt_number": Submission.attempt_number,
}


def review_conditions(review_in: Sequence[str], now: datetime) -> list[Any]:
    """Responses whose review is one of `review_in` (T2.10.13): "none" (not
    reviewed), a status, or "overdue" (in review past its due date)."""
    wanted = []
    if "none" in review_in:
        wanted.append(Submission.review_status.is_(None))
    statuses = [s for s in review_in if s in ("in_review", "approved", "rejected")]
    if statuses:
        wanted.append(Submission.review_status.in_(statuses))
    if "overdue" in review_in:
        wanted.append(and_(Submission.review_status == "in_review", Submission.review_due_at < now))
    return [or_(*wanted)] if wanted else []


def in_units_or_forms_of(unit_ids: Sequence[int], creator_id: int) -> Any:
    """A reviewer's limit (M5, as results' E1.6): responses counted under
    these units (results.repository's counted unit), or to forms they
    created. No units: only their own forms'."""
    from modules.results.repository import submission_conditions

    own_forms = select(Form.id).where(Form.created_by == creator_id)
    return or_(Submission.form_id.in_(own_forms), *submission_conditions(unit_ids=sorted(unit_ids)))


def list_submissions(
    db: Session,
    *,
    form_id: Optional[int] = None,
    customer_id: Optional[int] = None,
    user_id: Optional[int] = None,
    organisation_id: Optional[int] = None,
    status_in: Optional[list[str]] = None,
    submitter_search: Optional[str] = None,
    form_created_by: Optional[int] = None,
    conditions: Sequence[Any] = (),
    sort_by: str = "started_at",
    sort_dir: str = "desc",
    limit: int = 50,
    offset: int = 0,
) -> list[Submission]:
    # A list row (SubmissionRead) needs the form's columns and the submitter's
    # name, never the questions, the version snapshot or the answers, so
    # those aren't loaded for every row of the page.
    stmt = (
        select(Submission)
        .options(
            defer(Submission.answers),
            selectinload(Submission.form),
            selectinload(Submission.employee),
            selectinload(Submission.customer),
            selectinload(Submission.subject_employee),
            selectinload(Submission.subject_unit),
            # the review column names who reviews it (T2.10.13)
            selectinload(Submission.review_assignee),
        )
    )
    stmt = _apply_filters(
        stmt,
        form_id=form_id,
        customer_id=customer_id,
        user_id=user_id,
        organisation_id=organisation_id,
        status_in=status_in,
        submitter_search=submitter_search,
        form_created_by=form_created_by,
        conditions=conditions,
    )
    col = _SORT_COLUMNS.get(sort_by, Submission.started_at)
    # empty values last either way, and the id settles ties: without it rows
    # with equal values could repeat on one page and be missing from the next
    ordered = col.asc() if sort_dir == "asc" else col.desc()
    tie = Submission.id.asc() if sort_dir == "asc" else Submission.id.desc()
    stmt = stmt.order_by(ordered.nulls_last(), tie)
    return list(db.execute(stmt.limit(limit).offset(offset)).scalars().all())


def count_submissions(
    db: Session,
    *,
    form_id: Optional[int] = None,
    customer_id: Optional[int] = None,
    user_id: Optional[int] = None,
    organisation_id: Optional[int] = None,
    status_in: Optional[list[str]] = None,
    submitter_search: Optional[str] = None,
    form_created_by: Optional[int] = None,
    conditions: Sequence[Any] = (),
) -> int:
    stmt = select(func.count()).select_from(Submission)
    stmt = _apply_filters(
        stmt,
        form_id=form_id,
        customer_id=customer_id,
        user_id=user_id,
        organisation_id=organisation_id,
        status_in=status_in,
        submitter_search=submitter_search,
        form_created_by=form_created_by,
        conditions=conditions,
    )
    return db.execute(stmt).scalar_one()


def count_finalized_attempts(
    db: Session,
    *,
    form_id: int,
    user_id: Optional[int],
    customer_id: Optional[int],
    respondent_key: Optional[str] = None,
    statuses: Sequence[str] = ("submitted", "late"),
) -> int:
    """Finished attempts by one respondent: by id, or on an anonymous form by
    respondent_key. Naming nobody counts nothing."""
    stmt = select(func.count()).select_from(Submission).where(
        Submission.form_id == form_id,
        Submission.status.in_(statuses),
    )
    if user_id is not None:
        stmt = stmt.where(Submission.user_id == user_id)
    elif customer_id is not None:
        stmt = stmt.where(Submission.customer_id == customer_id)
    elif respondent_key is not None:
        stmt = stmt.where(Submission.respondent_key == respondent_key)
    else:
        return 0
    return db.execute(stmt).scalar_one()


def find_open_submission(
    db: Session,
    *,
    form_id: int,
    user_id: Optional[int],
    customer_id: Optional[int],
    respondent_key: Optional[str] = None,
) -> Optional[Submission]:
    stmt = (
        select(Submission)
        .options(
            selectinload(Submission.form).selectinload(Form.fields),
            selectinload(Submission.form_version),
        )
        .where(
            Submission.form_id == form_id,
            Submission.status == "in_progress",
        )
    )
    if user_id is not None:
        stmt = stmt.where(Submission.user_id == user_id)
    elif customer_id is not None:
        stmt = stmt.where(Submission.customer_id == customer_id)
    elif respondent_key is not None:
        stmt = stmt.where(
            Submission.respondent_key == respondent_key,
            Submission.user_id.is_(None),
            Submission.customer_id.is_(None),
        ).order_by(Submission.id.desc()).limit(1)
    else:
        return None
    return db.execute(stmt).scalars().first()


def create_submission(
    db: Session,
    *,
    form_id: int,
    customer_id: Optional[int],
    user_id: Optional[int],
    expires_at: Optional[datetime],
    attempt_number: int,
    form_version_id: Optional[int] = None,
    respondent_key: Optional[str] = None,
    hidden_fields: Optional[dict] = None,
    answers: Optional[dict] = None,
    question_order: Optional[dict] = None,
    subject_employee_id: Optional[int] = None,
    subject_unit_id: Optional[int] = None,
    subject_source: Optional[str] = None,
    commit: bool = True,
) -> Submission:
    submission = Submission(
        form_id=form_id,
        form_version_id=form_version_id,
        answers=answers or {},
        customer_id=customer_id,
        user_id=user_id,
        expires_at=expires_at,
        attempt_number=attempt_number,
        status="in_progress",
        respondent_key=respondent_key,
        hidden_fields=hidden_fields,
        question_order=question_order,
        subject_employee_id=subject_employee_id,
        subject_unit_id=subject_unit_id,
        subject_source=subject_source,
    )
    db.add(submission)
    if commit:
        db.commit()
    else:
        db.flush()
    db.refresh(submission)
    return submission


def finalized_after(
    db: Session, *, after_id: int, form_id: Optional[int] = None, limit: int = 200
) -> list[Submission]:
    """Submitted and late submissions with an id above `after_id`, oldest
    first, with what regrading needs: the form, the version answered and
    the respondent (for their unit)."""
    stmt = (
        select(Submission)
        .where(Submission.id > after_id, Submission.status.in_(("submitted", "late")))
        .options(
            selectinload(Submission.form).selectinload(Form.fields),
            selectinload(Submission.form_version),
            selectinload(Submission.employee),
        )
        .order_by(Submission.id)
        .limit(limit)
    )
    if form_id is not None:
        stmt = stmt.where(Submission.form_id == form_id)
    return list(db.execute(stmt).scalars().all())


def waiting_for_the_model(db: Session, *, since: datetime, limit: int) -> list[int]:
    """Finished submissions with a written answer the grading model couldn't
    be reached for, oldest first. Across organisations: a system job's list."""
    stmt = (
        select(Submission.id)
        .where(
            Submission.status.in_(("submitted", "late")),
            Submission.submitted_at >= since,
            func.jsonb_path_exists(Submission.scores, cast('$."text".*."flag" ? (@ == "unavailable")', JSONPATH)),
        )
        .order_by(Submission.id)
        .limit(limit)
    )
    return list(db.execute(stmt).scalars().all())


def lock_finalized(db: Session, submission_id: int) -> Optional[Submission]:
    """A finished submission, locked so a grader's save can't cross with a
    job's; None when someone holds it, or it's gone."""
    stmt = (
        select(Submission)
        .where(Submission.id == submission_id, Submission.status.in_(("submitted", "late")))
        .with_for_update(skip_locked=True, of=Submission)
        .execution_options(populate_existing=True)
    )
    return db.execute(stmt).scalar_one_or_none()


def save(db: Session, submission: Submission) -> Submission:
    """Commits the caller's change to a loaded submission. Every changed value
    was set here and none is generated by the database, so the objects are
    kept as they are instead of expired: expiring them made the response
    reload the submission, its form and its submitter (on every autosave)."""
    expire = db.expire_on_commit
    db.expire_on_commit = False
    try:
        db.commit()
    finally:
        db.expire_on_commit = expire
    return submission


def delete_submission(db: Session, submission: Submission) -> None:
    db.delete(submission)
    db.commit()


def expire_open_submissions_before(db: Session, cutoff: datetime) -> list[tuple[Submission, int]]:
    """Marks every in-progress attempt whose timer ended before `cutoff` as
    expired, in one statement, without committing (the caller adds the
    events first). Returns each changed submission with its organisation."""
    rows = db.execute(
        update(Submission)
        .where(
            Submission.form_id == Form.id,
            Submission.status == "in_progress",
            Submission.expires_at.is_not(None),
            Submission.expires_at < cutoff,
        )
        .values(status="expired")
        .returning(
            Submission.id, Submission.form_id, Submission.user_id, Submission.customer_id,
            Submission.attempt_number, Submission.score, Form.organisation_id,
        )
        .execution_options(synchronize_session=False)
    ).all()
    return [
        (
            Submission(
                id=r.id, form_id=r.form_id, user_id=r.user_id, customer_id=r.customer_id,
                attempt_number=r.attempt_number, score=r.score, status="expired",
            ),
            r.organisation_id,
        )
        for r in rows
    ]
