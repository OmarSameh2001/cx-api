from datetime import datetime
from typing import Any, Optional, Sequence

from sqlalchemy import Text, and_, case, cast, delete, distinct, extract, func, literal_column, not_, or_, select, true
from sqlalchemy.orm import Session, aliased, selectinload

from modules.employees.model import Employee
from modules.submissions.answer_rules import MAX_NUMBER
from modules.submissions.model import Submission
from modules.submissions.repository import sender_may_be_told
from modules.units.model import Unit

from .model import SubmissionValue as SV

FINISHED = ("submitted", "late")

TIME_BUCKETS = ("day", "week", "month")


def add_values(db: Session, rows: list[SV]) -> None:
    for row in rows:
        db.add(row)


def delete_values(db: Session, submission_id: int) -> None:
    db.execute(delete(SV).where(SV.submission_id == submission_id))


def unit_of_values(db: Session, submission_id: int) -> Optional[int]:
    """The unit a submission's answer rows count under, if it has rows."""
    return db.execute(
        select(SV.unit_id).where(SV.submission_id == submission_id).limit(1)
    ).scalar_one_or_none()


def _value_text():
    """Each answer as text, for grouping by answer: one row per selected
    option of a multiple-choice answer (the lateral join below), else the
    value in whichever column holds it."""
    options = (
        func.jsonb_array_elements_text(
            case(
                (func.jsonb_typeof(SV.value_json) == "array", SV.value_json),
                else_=literal_column("'[]'::jsonb"),
            )
        )
        .table_valued("value")
        .lateral("options")
    )
    expr = func.coalesce(
        options.c.value,
        SV.value_text,
        cast(SV.value_bool, Text),
        cast(SV.value_number, Text),
        cast(SV.value_date, Text),
    )
    return options, expr


# answers stored before the cap on numbers (answer_rules.MAX_NUMBER) may be huge,
# infinite or NaN: left out, so one of them can't overflow an average for the form
_SANE = func.abs(SV.value_number) <= MAX_NUMBER

_MEASURES = {
    "count": lambda: func.count(),
    "submissions": lambda: func.count(distinct(SV.submission_id)),
    "avg_number": lambda: func.avg(SV.value_number).filter(_SANE),
    "min_number": lambda: func.min(SV.value_number).filter(_SANE),
    "max_number": lambda: func.max(SV.value_number).filter(_SANE),
    "sum_number": lambda: func.sum(SV.value_number).filter(_SANE),
    "avg_score": lambda: func.avg(SV.score),
    "score_percent": lambda: 100 * func.sum(SV.score) / func.nullif(func.sum(SV.max_score), 0),
}

_COLUMNS = {
    "question_key": SV.question_key,
    "question_type": SV.question_type,
    "section_id": SV.section_id,
    "form_id": SV.form_id,
    "form_version_id": SV.form_version_id,
    "subject_employee_id": SV.subject_employee_id,
}


# --- conditions on submissions (T2.7.4) -------------------------------------------


def final_score():
    """The submission has a final score: scored, graded by today's rules and
    not waiting for a grader (an override is a verdict either way)."""
    return and_(
        Submission.score.is_not(None),
        # kept from older rules (E1.6): no breakdown, or a JSON null for one
        func.jsonb_typeof(Submission.scores) == "object",
        func.coalesce(Submission.scores["scored"].astext, "true") != "false",
        or_(
            func.coalesce(Submission.scores["pending"].astext, "[]") == "[]",
            func.coalesce(Submission.scores["overridden"].astext, "false") == "true",
        ),
    )


def _person():
    """Who an attempt belongs to: the employee, else the customer. None for
    answers whose author isn't kept (anonymous, public links)."""
    return func.coalesce(
        case((Submission.user_id.is_not(None), func.concat("e", Submission.user_id)), else_=None),
        case((Submission.customer_id.is_not(None), func.concat("c", Submission.customer_id)), else_=None),
    )


def counting_attempt(policy: str):
    """Of each person's finished attempts at a form only the best (highest
    score, the later one on a tie) or the latest counts (T2.11.15). Attempts
    that aren't finished, and those nobody can be named for, pass through.
    Scoped by the form of the query: ids are unique, so nothing crosses
    organisations."""
    if policy == "best":
        order = (Submission.score.desc().nulls_last(), Submission.id.desc())
    else:
        order = (func.coalesce(Submission.submitted_at, Submission.started_at).desc(), Submission.id.desc())
    rank = func.row_number().over(partition_by=(Submission.form_id, _person()), order_by=order)
    ranked = (
        select(Submission.id.label("id"), rank.label("rank"))
        .where(Submission.status.in_(FINISHED), _person().is_not(None))
        .subquery()
    )
    return or_(
        Submission.status.not_in(FINISHED),
        _person().is_(None),
        Submission.id.in_(select(ranked.c.id).where(ranked.c.rank == 1)),
    )


def _counted_unit():
    """The unit a submission counts under, like its answer rows: the branch
    it is about, else the one its rows have, else (no rows yet) the
    respondent's own."""
    respondent = aliased(Employee)
    of_rows = (
        select(SV.unit_id).where(SV.submission_id == Submission.id).limit(1)
        .correlate(Submission).scalar_subquery()
    )
    own = (
        select(respondent.unit_id).where(respondent.id == Submission.user_id)
        .correlate(Submission).scalar_subquery()
    )
    return func.coalesce(Submission.subject_unit_id, of_rows, own)


# for the dashboards (E3.8), which count the same way
person = _person


def _hides_sender():
    """Who sent a submission may not be told (submissions.service.
    is_anonymous_now), or retention has anonymised it, which also clears the
    key that says it was answered anonymously."""
    nobody_kept = and_(
        Submission.user_id.is_(None), Submission.customer_id.is_(None),
        # no contact may be stored as a JSON null
        func.coalesce(func.json_typeof(Submission.contact), "null") == "null",
        func.coalesce(Submission.respondent_key, "") != "",
    )
    return or_(nobody_kept, Submission.anonymised_at.is_not(None), not_(sender_may_be_told()))


# for charts of workflows (E4.6)
hides_sender = _hides_sender


def shown_unit():
    """The unit a submission may be said to be from: what anyone sees, groups
    by or filters on. The counted unit, but when its sender may not be told
    only the unit it is about: their own would help to tell who they are. A
    reviewer's limit goes by the counted unit all the same."""
    return case((_hides_sender(), Submission.subject_unit_id), else_=_counted_unit())


def submission_conditions(
    *,
    unit_ids: Optional[Sequence[int]] = None,
    asked_unit_ids: Optional[Sequence[int]] = None,
    subject_employee_ids: Optional[Sequence[int]] = None,
    statuses: Optional[Sequence[str]] = None,
    min_score: Optional[float] = None,
    max_score: Optional[float] = None,
    submitted_from: Optional[datetime] = None,
    submitted_to: Optional[datetime] = None,
    form_version_ids: Optional[Sequence[int]] = None,
    attempt_policy: str = "all",
) -> list[Any]:
    """Filters as conditions on Submission. Scoping to an organisation is the
    caller's: these never widen a query. An unfinished attempt's date is
    when it started.

    `unit_ids`: the units the caller may see. `asked_unit_ids`: the ones they
    chose to look at. Two conditions, never one set: a filter that found an
    anonymous submission by its sender's unit would tell that unit."""
    out: list[Any] = []
    if unit_ids is not None:
        out.append(_counted_unit().in_(list(unit_ids)))
    if asked_unit_ids is not None:
        out.append(shown_unit().in_(list(asked_unit_ids)))
    if subject_employee_ids:
        out.append(Submission.subject_employee_id.in_(list(subject_employee_ids)))
    if statuses:
        out.append(Submission.status.in_(list(statuses)))
    if form_version_ids:
        out.append(Submission.form_version_id.in_(list(form_version_ids)))
    if attempt_policy in ("best", "latest"):
        out.append(counting_attempt(attempt_policy))
    if min_score is not None or max_score is not None:
        out.append(final_score())
        if min_score is not None:
            out.append(Submission.score >= min_score)
        if max_score is not None:
            out.append(Submission.score <= max_score)
    when = func.coalesce(Submission.submitted_at, Submission.started_at)
    if submitted_from is not None:
        out.append(when >= submitted_from)
    if submitted_to is not None:
        out.append(when < submitted_to)
    return out


def _of_form(organisation_id: int, form_id: int) -> list[Any]:
    from modules.forms.model import Form

    owner = select(Form.id).where(Form.id == form_id, Form.organisation_id == organisation_id)
    return [Submission.form_id.in_(owner)]


def overview(
    db: Session, *, organisation_id: int, form_id: int, conditions: Sequence[Any], average_attempts: bool = False
) -> dict[str, Any]:
    """A form's attempts counted by status, with the average final score and
    the average and median seconds of the finished ones that were timed."""
    finished = Submission.status.in_(FINISHED)
    scored = and_(finished, final_score())
    # a response answered in one request has no time to count
    seconds = func.nullif(
        func.greatest(extract("epoch", Submission.submitted_at - Submission.started_at), 0), 0,
    )
    timed = and_(finished, seconds.is_not(None))
    stmt = select(
        *(func.count().filter(Submission.status == s).label(s)
          for s in ("in_progress", "submitted", "late", "expired")),
        func.count().filter(scored).label("scored"),
        func.avg(Submission.score).filter(scored).label("avg_score"),
        func.count().filter(timed).label("timed"),
        func.avg(seconds).filter(timed).label("avg_seconds"),
        func.percentile_cont(0.5).within_group(seconds).filter(timed).label("median_seconds"),
    ).select_from(Submission).where(*_of_form(organisation_id, form_id), *conditions)
    row = dict(db.execute(stmt).mappings().one())
    # the points behind the average score (T2.11.4): earned and possible per
    # response, over the responses that have a final score
    per_response = (
        select(SV.submission_id, func.sum(SV.score).label("earned"), func.sum(SV.max_score).label("possible"))
        .where(SV.organisation_id == organisation_id, SV.form_id == form_id)
        .group_by(SV.submission_id)
        .subquery()
    )
    points = db.execute(
        select(func.avg(per_response.c.earned), func.avg(per_response.c.possible))
        .select_from(Submission)
        .join(per_response, per_response.c.submission_id == Submission.id)
        .where(*_of_form(organisation_id, form_id), *conditions, scored)
    ).one()
    row["avg_points"], row["avg_max_points"] = points
    if average_attempts:
        # T2.11.15: each person counts once, at the mean of their attempts
        who = func.coalesce(_person(), func.concat("s", Submission.id))
        mine = (
            select(
                func.avg(Submission.score).label("score"),
                func.avg(per_response.c.earned).label("earned"),
                func.avg(per_response.c.possible).label("possible"),
            )
            .select_from(Submission)
            .join(per_response, per_response.c.submission_id == Submission.id, isouter=True)
            .where(*_of_form(organisation_id, form_id), *conditions, scored)
            .group_by(who)
            .subquery()
        )
        row["avg_score"], row["avg_points"], row["avg_max_points"] = db.execute(
            select(func.avg(mine.c.score), func.avg(mine.c.earned), func.avg(mine.c.possible))
        ).one()
    return row


def subjects_of_form(
    db: Session, *, organisation_id: int, form_id: int, conditions: Sequence[Any]
) -> tuple[set[int], list[tuple[int, str]]]:
    """(the units a form's responses may be said to be from, the employees
    they are about as (id, name))."""
    scope = [*_of_form(organisation_id, form_id), Submission.status.in_(FINISHED), *conditions]
    unit = shown_unit().label("unit_id")
    rows = db.execute(select(unit).select_from(Submission).where(*scope).distinct()).all()
    units = {r[0] for r in rows if r[0] is not None}
    people = db.execute(
        select(Employee.id, Employee.first_name, Employee.last_name)
        .where(
            Employee.organisation_id == organisation_id,
            Employee.id.in_(
                select(Submission.subject_employee_id)
                .where(*scope, Submission.subject_employee_id.is_not(None))
            ),
        )
        .order_by(Employee.first_name, Employee.last_name, Employee.id)
    ).all()
    return units, [(i, f"{a} {b}") for i, a, b in people]


def units_of_organisation(db: Session, *, organisation_id: int) -> list[Unit]:
    return list(db.execute(
        select(Unit).where(Unit.organisation_id == organisation_id).order_by(Unit.name, Unit.id)
    ).scalars().all())


def count_submissions(db: Session, *, organisation_id: int, form_id: int, conditions: Sequence[Any]) -> int:
    return db.execute(
        select(func.count()).select_from(Submission).where(*_of_form(organisation_id, form_id), *conditions)
    ).scalar_one()


def submissions_after(
    db: Session, *, organisation_id: int, form_id: int, conditions: Sequence[Any], after_id: int, limit: int
) -> list[Submission]:
    """The form's submissions with an id above `after_id`, oldest first, with
    who answered and what they are about."""
    return list(db.execute(
        select(Submission)
        .where(*_of_form(organisation_id, form_id), Submission.id > after_id, *conditions)
        .options(
            selectinload(Submission.employee), selectinload(Submission.customer),
            selectinload(Submission.subject_employee), selectinload(Submission.subject_unit),
        )
        .order_by(Submission.id)
        .limit(limit)
    ).scalars().all())


def _asked_units(organisation_id: int, unit_ids: Sequence[int]):
    """An answer row's unit is one of these, as submission_conditions'
    `asked_unit_ids`: the unit its row has, or for a hidden sender only the
    one the submission is about."""
    unit = case((_hides_sender(), Submission.subject_unit_id), else_=SV.unit_id)
    return (
        select(Submission.id)
        .where(Submission.id == SV.submission_id, Submission.organisation_id == organisation_id,
               unit.in_(list(unit_ids)))
        .correlate(SV).exists()
    )


def _value_conditions(
    *,
    organisation_id: int,
    form_id: Optional[int] = None,
    form_version_ids: Optional[Sequence[int]] = None,
    question_keys: Optional[Sequence[str]] = None,
    unit_ids: Optional[Sequence[int]] = None,
    asked_unit_ids: Optional[Sequence[int]] = None,
    subject_employee_ids: Optional[Sequence[int]] = None,
    submitted_from: Optional[datetime] = None,
    submitted_to: Optional[datetime] = None,
    statuses: Optional[Sequence[str]] = None,
    min_score: Optional[float] = None,
    max_score: Optional[float] = None,
    attempt_policy: str = "all",
) -> list[Any]:
    """Conditions on answer rows. The organisation is always one of them."""
    out: list[Any] = [SV.organisation_id == organisation_id]
    if form_id is not None:
        out.append(SV.form_id == form_id)
    if form_version_ids:
        out.append(SV.form_version_id.in_(form_version_ids))
    if question_keys:
        out.append(SV.question_key.in_(question_keys))
    if unit_ids is not None:
        out.append(SV.unit_id.in_(unit_ids))
    if asked_unit_ids is not None:
        out.append(_asked_units(organisation_id, asked_unit_ids))
    if subject_employee_ids:
        out.append(SV.subject_employee_id.in_(subject_employee_ids))
    if submitted_from is not None:
        out.append(SV.submitted_at >= submitted_from)
    if submitted_to is not None:
        out.append(SV.submitted_at < submitted_to)
    on_submission = submission_conditions(
        statuses=statuses, min_score=min_score, max_score=max_score, attempt_policy=attempt_policy,
    )
    if on_submission:
        out.append(SV.submission_id.in_(select(Submission.id).where(*on_submission)))
    return out


def json_answers(db: Session, *, limit: int, **filters: Any) -> dict[str, list[Any]]:
    """The JSON answers (lists, objects) per question key, newest first, at
    most `limit` in all: what a ranking's summary is worked out from."""
    out: dict[str, list[Any]] = {}
    for key, value in db.execute(
        select(SV.question_key, SV.value_json)
        .where(*_value_conditions(**filters), SV.value_json.is_not(None))
        .order_by(SV.submitted_at.desc(), SV.id.desc())
        .limit(limit)
    ).all():
        out.setdefault(key, []).append(value)
    return out


def latest_texts(db: Session, *, per_question: int, max_chars: int, **filters: Any) -> dict[str, list[str]]:
    """The latest text answers per question key."""
    rank = func.row_number().over(
        partition_by=SV.question_key, order_by=(SV.submitted_at.desc(), SV.id.desc()),
    ).label("rank")
    ranked = (
        select(SV.question_key, func.left(SV.value_text, max_chars).label("text"), rank)
        .where(*_value_conditions(**filters), SV.value_text.is_not(None))
        .subquery()
    )
    out: dict[str, list[str]] = {}
    for key, text in db.execute(
        select(ranked.c.question_key, ranked.c.text)
        .where(ranked.c.rank <= per_question)
        .order_by(ranked.c.question_key, ranked.c.rank)
    ).all():
        out.setdefault(key, []).append(text)
    return out


def aggregate(
    db: Session,
    *,
    organisation_id: int,
    group_by: Sequence[str],
    measures: Sequence[str],
    limit: int = 1000,
    **filters: Any,
) -> tuple[list[dict[str, Any]], bool]:
    """Rows of {group column: value, measure: value}, ordered by the group
    columns, and whether there were more than `limit`. The organisation is
    always applied; `unit_ids` and `asked_unit_ids` (when given) restrict to
    those units, so answers without a unit are left out."""
    groups = []
    stmt = select().select_from(SV)
    for name in group_by:
        if name == "value":
            options, expr = _value_text()
            stmt = stmt.outerjoin(options, true())
            groups.append(expr.label("value"))
        elif name in TIME_BUCKETS:
            # the unit inline (it is one of TIME_BUCKETS): as a bound parameter the
            # select and the GROUP BY would get different ones, which Postgres refuses
            groups.append(func.date_trunc(literal_column(f"'{name}'"), SV.submitted_at).label("period"))
        elif name == "unit_id":
            # from a subquery, so that what is grouped by is plain columns
            sender = (
                select(Submission.id, Submission.subject_unit_id, _hides_sender().label("hidden"))
                .where(Submission.organisation_id == organisation_id)
                .subquery("sender")
            )
            stmt = stmt.join(sender, sender.c.id == SV.submission_id)
            groups.append(case((sender.c.hidden, sender.c.subject_unit_id), else_=SV.unit_id).label("unit_id"))
        else:
            groups.append(_COLUMNS[name].label(name))
    stmt = stmt.add_columns(*groups, *(_MEASURES[m]().label(m) for m in measures))

    stmt = stmt.where(*_value_conditions(organisation_id=organisation_id, **filters))

    if groups:
        stmt = stmt.group_by(*groups).order_by(*(g.asc().nulls_last() for g in groups))
    rows = db.execute(stmt.limit(limit + 1)).mappings().all()
    return [dict(r) for r in rows[:limit]], len(rows) > limit


GRID_TYPES = ("likert", "choice_grid", "checkbox_grid")


def grid_counts(
    db: Session,
    *,
    organisation_id: int,
    form_id: int,
    limit: int = 5000,
    **filters: Any,
) -> list[dict[str, Any]]:
    """Answers per row and column of grid questions: rows of
    {question_key, row, column, count}. A grid answer is {row: column}, or
    {row: [columns]} for checkbox grids, in value_json."""
    rows = (
        func.jsonb_each(
            case(
                (func.jsonb_typeof(SV.value_json) == "object", SV.value_json),
                else_=literal_column("'{}'::jsonb"),
            )
        )
        .table_valued("key", "value")
        .lateral("grid_rows")
    )
    columns = (
        func.jsonb_array_elements_text(
            case(
                (func.jsonb_typeof(rows.c.value) == "array", rows.c.value),
                else_=func.jsonb_build_array(rows.c.value),
            )
        )
        .table_valued("value")
        .lateral("grid_columns")
    )
    stmt = (
        select(
            SV.question_key.label("question_key"),
            rows.c.key.label("row"),
            columns.c.value.label("column"),
            func.count().label("count"),
        )
        .select_from(SV)
        .join(rows, true())
        .join(columns, true())
        .where(
            *_value_conditions(organisation_id=organisation_id, form_id=form_id, **filters),
            SV.question_type.in_(GRID_TYPES),
        )
    )
    stmt = stmt.group_by(SV.question_key, rows.c.key, columns.c.value).limit(limit)
    return [dict(r) for r in db.execute(stmt).mappings().all()]
