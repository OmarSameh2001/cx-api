"""Results (E1.6): one row per answer of a finished submission, and queries
over them.

Rows are written by the submissions service when a submission is finalized
or regraded (it owns grading); this module turns answers into rows and
answers results queries, scoped by the rules below.

Who sees what (I10):
- organisation admins: every result in the organisation;
- a form's creator: every result of that form (query with its form_id);
- employees who review submissions (submissions:read): the results of
  their own units, i.e. their unit and every unit under it, from the token;
- anyone else: nothing (403).

Whose results those are goes by the unit a response counts under. The units
anyone can see, group by or filter on are another matter: for a response whose
sender may not be told (anonymous, or anonymised by retention), only the unit
it is about (repository.shown_unit).
"""

from datetime import date, datetime
from typing import Any, NamedTuple, Optional

from sqlalchemy.orm import Session

from common.errors import AppError
from modules.auth.dto import EmployeePrincipal
from modules.forms import access as form_access
from modules.forms import repository as forms_repository
from modules.forms.dto import (
    DISPLAY_TYPES, GRID_TYPES, METRIC_TAG_TYPES, measures_metric, read_config, read_question_scoring,
    split_choices,
)
from modules.forms.logic import OTHER
from modules.units import repository as units_repository
from modules.submissions.answer_rules import DURATION_PATTERN, NOT_APPLICABLE, as_number, point_range

from . import repository
from .dto import (
    CesMetric, CsatMetric, ExportQuery, FilterOption, FilterOptions, GridRowSummary, Metrics, NpsMetric,
    NpsSummary, OverviewQuery, OverviewResponse, QuestionSummary, RankSummary, ResultsFilters, ResultsQuery,
    ResultsResponse, SummaryQuery, SummaryResponse, ValueCount,
)
from .model import SubmissionValue


# answers stored in value_number
NUMBER_TYPES = {"scale", "nps", "rating", "number", "currency", "slider"}


def _is_empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _typed(field_type: str, value: Any, options: Optional[list[str]] = None) -> dict[str, Any]:
    """The value columns for one answer. Answers were validated on submit;
    anything older that doesn't fit its type is kept in value_json."""
    try:
        if field_type == "multi_choice" or (field_type == "image_choice" and not isinstance(value, str)):
            parts = split_choices(value, options) if isinstance(value, str) else list(value)
            return {"value_json": [str(p).strip() for p in parts if str(p).strip()]}
        if field_type == "boolean":
            if isinstance(value, bool):
                return {"value_bool": value}
            if str(value).strip().lower() in ("true", "false"):
                return {"value_bool": str(value).strip().lower() == "true"}
        elif field_type == "scale" and value == NOT_APPLICABLE:
            # "not applicable" is an answer, but not a point: averages skip it
            return {"value_text": NOT_APPLICABLE}
        elif field_type in NUMBER_TYPES:
            number = as_number(value)
            if number is not None:
                return {"value_number": number}
        elif field_type in GRID_TYPES:
            # {row: column}, or {row: [columns]} for checkbox grids
            if isinstance(value, dict):
                return {"value_json": value}
        elif field_type == "date":
            # a day without its year (--MM-DD) or with a time is kept as written
            if isinstance(value, str):
                return {"value_date": date.fromisoformat(value)} if len(value) == 10 else {"value_text": value}
        elif field_type == "time" and isinstance(value, str) and DURATION_PATTERN.match(value):
            # a duration (T2.10.7): as written, and in seconds for averages
            h, m, sec = (int(p) for p in value.split(":"))
            return {"value_text": value, "value_number": float(h * 3600 + m * 60 + sec)}
        elif field_type == "file":
            if isinstance(value, dict):
                return {"value_json": value}
        elif isinstance(value, str):
            return {"value_text": value}
    except (TypeError, ValueError):
        pass
    return {"value_json": value}


def duration_of(submission) -> Optional[int]:
    """Seconds from starting a response to submitting it. None when it wasn't
    timed: a public response sent without the time its form was opened has
    the same start and end."""
    if not submission.started_at or not submission.submitted_at:
        return None
    seconds = max(0, int((submission.submitted_at - submission.started_at).total_seconds()))
    if seconds == 0 and submission.user_id is None:
        return None
    return seconds


def build_values(
    submission, form, questions: dict[int, tuple[float, float]], *, unit_id: Optional[int]
) -> list[SubmissionValue]:
    """One row per answered question of a finalized submission. `form` is
    the version answered; `questions` holds the graded questions' (earned,
    possible) points."""
    answers = submission.answers or {}
    duration = duration_of(submission)
    rows = []
    for field in form.fields:
        value = answers.get(str(field.id))
        if _is_empty(value):
            continue
        earned, possible = questions.get(field.id, (None, None))
        rows.append(
            SubmissionValue(
                submission_id=submission.id,
                organisation_id=form.organisation_id,
                form_id=form.id,
                form_version_id=submission.form_version_id,
                field_id=field.id,
                question_key=field.key or str(field.id),
                question_type=field.type,
                section_id=field.section_id,
                score=earned,
                max_score=possible,
                subject_employee_id=getattr(submission, "subject_employee_id", None),
                unit_id=unit_id,
                submitted_at=submission.submitted_at,
                duration_seconds=duration,
                **_typed(field.type, value, field.options),
            )
        )
    return rows


def add_values(db: Session, submission, form, questions, *, unit_id: Optional[int]) -> None:
    """Rows for a submission finalized just now (it has none yet). No commit."""
    repository.add_values(db, build_values(submission, form, questions, unit_id=unit_id))


def replace_values(db: Session, submission, form, questions, *, unit_id: Optional[int]) -> None:
    """Rewrites a submission's rows, for a regrade. No commit."""
    repository.delete_values(db, submission.id)
    repository.add_values(db, build_values(submission, form, questions, unit_id=unit_id))


def unit_of(db: Session, submission_id: int) -> Optional[int]:
    """The unit a submission's rows count under now (kept through edits and regrades)."""
    return repository.unit_of_values(db, submission_id)


def _visible_units(employee: EmployeePrincipal) -> set[int]:
    units = set(employee.assigned_unit_ids or [])
    if employee.unit_id is not None:
        units.add(employee.unit_id)
    return units


def visible_units(employee: EmployeePrincipal) -> set[int]:
    """The units whose results a reviewer who isn't an admin sees: their own
    and those under it. Submissions are limited the same way (M5)."""
    return _visible_units(employee)


def reviews_whole_organisation(employee: EmployeePrincipal, form=None) -> bool:
    """An admin, and a form's creator for that form, see every unit (E1.6)."""
    return employee.is_admin or (form is not None and form.created_by == employee.id)


def _json_value(v: Any) -> Any:
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    # avg() comes back as a Decimal for integer columns; ours are floats,
    # but keep the response plain JSON either way
    if v is not None and not isinstance(v, (bool, int, float, str)):
        return float(v)
    return v


def wanted_units(db: Session, *, organisation_id: int, filters: ResultsFilters) -> Optional[set[int]]:
    """The units the filters ask for (None: all): the units, with those under
    them if asked, narrowed to the branches."""
    units: Optional[set[int]] = set(filters.unit_ids) if filters.unit_ids is not None else None
    if units and filters.include_sub_units:
        units = units_repository.descendants_in_organisation(db, sorted(units), organisation_id)
    if filters.branch_ids is not None:
        branches = set(filters.branch_ids)
        units = branches if units is None else units & branches
    return units


class Units(NamedTuple):
    """The units a caller's results are limited to, and the ones their filters
    ask for (None: all). Kept apart: the limit goes by the unit a response
    counts under, the filters by the one that may be shown."""
    limit: Optional[set[int]]
    asked: Optional[set[int]] = None

    @property
    def none(self) -> bool:
        """No response can be in both."""
        if self.limit is None:
            return self.asked is not None and not self.asked
        return not (self.limit if self.asked is None else self.limit & self.asked)


def scope_of(
    db: Session, *, employee: EmployeePrincipal, form_id: Optional[int]
) -> tuple[Optional[Any], Optional[set[int]], str]:
    """The form asked about, the units the caller's results are limited to
    (None: no limit) and what they cover. Raises unless the caller may see
    results (see the module docstring)."""
    form = None
    if form_id is not None:
        form = forms_repository.get_form(db, form_id)
        if form is None or form.organisation_id != employee.organisation_id:
            raise AppError(404, "forms.not_found")

    whole_organisation = reviews_whole_organisation(employee, form)
    if not whole_organisation and not form_access.can_review_all(employee):
        raise AppError(403, "results.view_denied")

    if whole_organisation:
        return form, None, "organisation"
    return form, _visible_units(employee), "units"


def units_of(employee: EmployeePrincipal) -> tuple[Optional[set[int]], str]:
    """scope_of for what isn't a form's: the caller's units (None: no limit) and what they cover."""
    if reviews_whole_organisation(employee, None):
        return None, "organisation"
    return _visible_units(employee), "units"


def _scope(
    db: Session, *, employee: EmployeePrincipal, form_id: Optional[int], filters: ResultsFilters
) -> tuple[Optional[Any], Units, str]:
    """scope_of, with the units the filters ask for."""
    form, limit, scope = scope_of(db, employee=employee, form_id=form_id)
    return form, Units(limit, wanted_units(db, organisation_id=employee.organisation_id, filters=filters)), scope


def policy_of(form) -> str:
    """Which attempts of a person count (T2.11.15). "average" keeps every
    attempt in answer-level queries and averages scores in the overview."""
    from modules.forms.behaviour import settings_of

    return settings_of(form).attempt_policy if form is not None else "all"


def _filter_args(filters: ResultsFilters, units: Units, form=None) -> dict[str, Any]:
    return {
        "attempt_policy": policy_of(form),
        "form_version_ids": filters.form_version_ids,
        "question_keys": filters.question_keys,
        "unit_ids": sorted(units.limit) if units.limit is not None else None,
        "asked_unit_ids": sorted(units.asked) if units.asked is not None else None,
        "subject_employee_ids": filters.subject_employee_ids,
        "submitted_from": filters.submitted_from,
        "submitted_to": filters.submitted_to,
        "statuses": filters.statuses,
        "min_score": filters.min_score,
        "max_score": filters.max_score,
    }


def submission_args(filters: ResultsFilters, units: Units, form=None) -> dict[str, Any]:
    """The filters that apply to whole submissions (repository.submission_conditions)."""
    args = _filter_args(filters, units, form)
    args.pop("question_keys")
    return args


def query(db: Session, *, employee: EmployeePrincipal, payload: ResultsQuery) -> ResultsResponse:
    form, units, scope = _scope(db, employee=employee, form_id=payload.form_id, filters=payload.filters)
    if units.none:
        return ResultsResponse(rows=[], truncated=False, scope=scope)

    rows, truncated = repository.aggregate(
        db,
        organisation_id=employee.organisation_id,
        group_by=payload.group_by,
        measures=payload.measures,
        form_id=payload.form_id,
        limit=payload.limit,
        **_filter_args(payload.filters, units, form),
    )
    return ResultsResponse(
        rows=[{k: _json_value(v) for k, v in row.items()} for row in rows],
        truncated=truncated,
        scope=scope,
    )


# --- per-question summaries (E2.1) ---------------------------------------------
# Each question type is summarised its own way: choices as counts per option,
# numbers as average, range and distribution, NPS with its three groups, grids
# as counts per row and column, free answers as a count.

# answers whose distribution is counted per value
_COUNTED_TYPES = {
    "lookup",
    "single_choice", "multi_choice", "dropdown", "image_choice", "boolean",
    "scale", "nps", "rating",
}
# distributions over a number range get every point, answered or not
_POINT_TYPES = {"scale", "nps", "rating"}
# summarised by their latest answers
_TEXT_TYPES = {"text", "long_text"}
MAX_SAMPLES = 5
MAX_SAMPLE_CHARS = 300


def nps_groups(distribution: dict[str, int]) -> dict[str, Any]:
    """Promoters (9–10), passives (7–8), detractors (0–6) and the score:
    % promoters − % detractors, from −100 to 100 (None without answers)."""
    groups = {"promoters": 0, "passives": 0, "detractors": 0}
    for value, count in distribution.items():
        point = as_number(value)
        if point is None:
            continue
        key = "promoters" if point >= 9 else "passives" if point >= 7 else "detractors"
        groups[key] += count
    total = sum(groups.values())
    score = round(100 * (groups["promoters"] - groups["detractors"]) / total, 1) if total else None
    return {**groups, "score": score}


def nps_group(point: Any) -> Optional[str]:
    number = as_number(point)
    if number is None:
        return None
    return "promoter" if number >= 9 else "passive" if number >= 7 else "detractor"


def _value_key(field_type: str, value: Any) -> str:
    """A grouped value as the answer is written: 7 not "7.0", true not "True"."""
    if field_type == "boolean":
        return str(value).lower()
    number = as_number(value) if field_type in _POINT_TYPES else None
    if number is not None and number == int(number):
        return str(int(number))
    return str(value)


def _choices(field) -> list[str]:
    """The answers a question offers, in order, for a distribution that
    shows options nobody picked."""
    if field.type in ("single_choice", "multi_choice", "dropdown", "image_choice"):
        return list(field.options or [])
    if field.type == "boolean":
        return ["true", "false"]
    if field.type in _POINT_TYPES:
        low, high = point_range(field)
        points = [str(p) for p in range(low, high + 1)]
        config = read_config(field.type, field.config)
        if field.type == "scale" and config is not None and config.allow_na:
            points.append(NOT_APPLICABLE)
        return points
    return []


def ranking_summary(options: list[str], rankings: list[Any]) -> list[RankSummary]:
    """Each option's average place (1 = first) and how often it came first,
    over the rankings given (T2.10.9)."""
    places: dict[str, list[int]] = {o: [] for o in options}
    for ranking in rankings:
        if not isinstance(ranking, list):
            continue
        for i, option in enumerate(ranking):
            if isinstance(option, str):
                places.setdefault(option, []).append(i + 1)
    return [
        RankSummary(
            option=o, ranked=len(p), first=sum(1 for x in p if x == 1),
            average=round(sum(p) / len(p), 2) if p else None,
        )
        for o, p in places.items()
    ]


def summarize_question(
    field, totals: dict[str, Any], counts: dict[str, int], grid: dict, earlier_options: frozenset[str] = frozenset(),
) -> QuestionSummary:
    """One question's summary from its aggregates: `totals` (count,
    submissions, avg/min/max_number), `counts` (answers per value) and
    `grid` ({row: {column: count}}). `earlier_options`: what the question
    offered in earlier versions, so an option renamed since isn't taken for
    an "Other" answer."""
    summary = QuestionSummary(
        key=field.key or str(field.id),
        field_id=field.id,
        type=field.type,
        question=field.question,
        answered=int(totals.get("submissions") or 0),
        tags=list(getattr(field, "tags", None) or []),
    )
    if field.type in NUMBER_TYPES:
        for name in ("avg_number", "min_number", "max_number"):
            value = totals.get(name)
            setattr(summary, name.replace("_number", ""), None if value is None else float(value))
    if field.type in _COUNTED_TYPES:
        offered = _choices(field)
        seen = {_value_key(field.type, v): int(c) for v, c in counts.items() if v is not None}
        merged = {value: seen.pop(value, 0) for value in offered}
        config = read_config(field.type, field.config)
        if getattr(config, "allow_other", False):
            # "Other" answers count as one value; their texts, most given
            # first, are listed with it (T2.10.2). Options an earlier version
            # offered (renamed or removed since) stay apart, as below.
            other = {v: c for v, c in seen.items() if v not in earlier_options}
            merged[OTHER] = sum(other.values())
            summary.samples = [t for t, _ in sorted(other.items(), key=lambda tc: -tc[1])][:MAX_SAMPLES]
            seen = {v: c for v, c in seen.items() if v in earlier_options}
        # answers the version no longer offers (renamed options) stay visible
        merged.update(seen)
        summary.distribution = [ValueCount(value=v, count=c) for v, c in merged.items()]
        if field.type == "nps":
            summary.nps = NpsSummary(**nps_groups(merged))
    if field.type in GRID_TYPES:
        config = read_config(field.type, field.config)
        rows = list(config.rows) if config else list(grid)
        columns = list(config.columns) if config else sorted({c for r in grid.values() for c in r})
        summary.grid = [
            GridRowSummary(row=row, counts={col: int(grid.get(row, {}).get(col, 0)) for col in columns})
            for row in rows
        ]
    return summary


def _earlier_options(db: Session, form, fields) -> dict[str, frozenset[str]]:
    """The options each question that takes "Other" answers offered in every
    version of the form, by question key."""
    from modules.forms import repository as forms_repository

    wanted = {
        f.key for f in fields
        if f.key and f.type in _COUNTED_TYPES and getattr(read_config(f.type, f.config), "allow_other", False)
    }
    if not wanted:
        return {}
    found: dict[str, set[str]] = {k: set() for k in wanted}
    for version in forms_repository.list_versions(db, form.id):
        for f in (version.snapshot or {}).get("fields") or []:
            if f.get("key") in wanted:
                found[f["key"]].update(str(o) for o in f.get("options") or [])
    return {k: frozenset(v) for k, v in found.items()}


def summary(db: Session, *, employee: EmployeePrincipal, payload: SummaryQuery, locale: str = "en") -> SummaryResponse:
    """Every question of the form's current version, summarised over the
    answers the caller may see. Answers are followed by question key, so
    earlier versions count too (unless the filters pick versions)."""
    from modules.forms import logic
    from modules.forms.service import published

    form, units, scope = _scope(db, employee=employee, form_id=payload.form_id, filters=payload.filters)
    view = published(form) or form
    # as respondents meet them: section by section
    fields = [f for f in logic.ordered_fields(view) if f.type not in DISPLAY_TYPES]
    if units.none:
        totals, counts, grid, samples, rankings = {}, {}, {}, {}, {}
    else:
        args = {
            "organisation_id": employee.organisation_id,
            "form_id": form.id,
            **_filter_args(payload.filters, units, form),
        }
        limit = 5000
        rows, _ = repository.aggregate(
            db, group_by=["question_key"], measures=["count", "submissions", "avg_number", "min_number", "max_number"],
            limit=limit, **args,
        )
        totals = {r["question_key"]: r for r in rows}
        # only questions answered from a list: free text would crowd them out of the limit
        counted = {f.key or str(f.id) for f in fields if f.type in _COUNTED_TYPES}
        if payload.filters.question_keys is not None:
            counted &= set(payload.filters.question_keys)
        rows = []
        if counted:
            rows, _ = repository.aggregate(
                db, group_by=["question_key", "value"], measures=["count"], limit=limit,
                **{**args, "question_keys": sorted(counted)},
            )
        counts: dict[str, dict] = {}
        for r in rows:
            counts.setdefault(r["question_key"], {})[r["value"]] = r["count"]
        grid: dict[str, dict] = {}
        for r in repository.grid_counts(db, limit=limit, **args):
            grid.setdefault(r["question_key"], {}).setdefault(r["row"], {})[r["column"]] = r["count"]
        texts = {f.key or str(f.id) for f in fields if f.type in _TEXT_TYPES}
        if payload.filters.question_keys is not None:
            texts &= set(payload.filters.question_keys)
        rankings: dict[str, list[Any]] = {}
        ranked = {f.key or str(f.id) for f in fields if f.type == "ranking"}
        if payload.filters.question_keys is not None:
            ranked &= set(payload.filters.question_keys)
        if ranked:
            rankings = repository.json_answers(db, limit=limit, **{**args, "question_keys": sorted(ranked)})
        samples = {}
        if texts:
            samples = repository.latest_texts(
                db, per_question=MAX_SAMPLES, max_chars=MAX_SAMPLE_CHARS,
                **{**args, "question_keys": sorted(texts)},
            )

    from modules.forms.service import lookup_labeller

    labeller = lookup_labeller(db, form.organisation_id, locale)
    earlier = _earlier_options(db, form, fields)
    questions = []
    for f in fields:
        key = f.key or str(f.id)
        one = summarize_question(
            f, totals.get(key, {}), counts.get(key, {}), grid.get(key, {}), earlier.get(key, frozenset()),
        )
        if f.type in _TEXT_TYPES:
            one.samples = samples.get(key, [])
        if f.type == "ranking":
            one.ranking = ranking_summary(list(f.options or []), rankings.get(key, []))
        if f.type == "lookup" and one.distribution:
            one.labels = {d.value: str(labeller(f, d.value)) for d in one.distribution}
        questions.append(one)
    return SummaryResponse(form_id=form.id, scope=scope, questions=questions)


# --- overview (T2.7.1) -----------------------------------------------------------


def _percent(part: int, whole: int) -> Optional[float]:
    return round(100 * part / whole, 1) if whole else None


def _float(value: Any) -> Optional[float]:
    return None if value is None else float(value)


def _round_points(value: Any) -> Optional[float]:
    return None if value is None else round(float(value), 2)


_STATUSES = ("in_progress", "submitted", "late", "expired")


def overview(db: Session, *, employee: EmployeePrincipal, payload: OverviewQuery) -> OverviewResponse:
    """How many responses a form got, how many attempts finished, their
    average score and time, and NPS, CSAT and CES from its tagged questions."""
    form, units, scope = _scope(db, employee=employee, form_id=payload.form_id, filters=payload.filters)
    if units.none:
        row: dict[str, Any] = {}
    else:
        row = repository.overview(
            db, organisation_id=employee.organisation_id, form_id=form.id,
            conditions=repository.submission_conditions(**submission_args(payload.filters, units, form)),
            average_attempts=policy_of(form) == "average",
        )
    by_status = {s: int(row.get(s) or 0) for s in _STATUSES}
    started = sum(by_status.values())
    responses = by_status["submitted"] + by_status["late"]
    return OverviewResponse(
        form_id=form.id, scope=scope, started=started, responses=responses, by_status=by_status,
        # among attempts picked by status the share that finished says nothing
        completion_rate=None if payload.filters.statuses else _percent(responses, started),
        scored_responses=int(row.get("scored") or 0),
        average_score=_float(row.get("avg_score")),
        average_points=_round_points(row.get("avg_points")),
        average_max_points=_round_points(row.get("avg_max_points")),
        timed_responses=int(row.get("timed") or 0),
        average_seconds=_float(row.get("avg_seconds")),
        median_seconds=_float(row.get("median_seconds")),
        metrics=metrics(db, form=form, filters=payload.filters, units=units),
    )


# --- NPS, CSAT and CES from tagged questions (T2.7.3) ----------------------------
# A question's tags are those of the newest published version that has it, so
# tagging it (and publishing) covers the answers it already got, and a
# question since removed keeps counting. Each answer is read on the scale of
# the version it answered.

CSAT_FROM = 0.75  # the top quarter of the scale: 4-5 of 5, 6-7 of 7
CES_EASY_ABOVE = 0.5


def _position(field, value: Any, *, reverse: bool) -> Optional[float]:
    """Where an answer sits on its scale, 0 (worst) to 1 (best)."""
    if field.type == "boolean":
        return {"true": 1.0, "false": 0.0}.get(str(value).lower())
    number = as_number(value)
    if number is None:
        return None
    low, high = point_range(field)
    if high <= low or not low <= number <= high:
        return None
    position = (number - low) / (high - low)
    return 1 - position if reverse else position


def metrics(db: Session, *, form, filters: ResultsFilters, units: Units) -> Metrics:
    from modules.forms.model import VersionField

    newest: dict[str, VersionField] = {}
    by_version: dict[tuple[int, str], VersionField] = {}
    for version in forms_repository.list_versions(db, form.id):  # newest first
        for data in (version.snapshot or {}).get("fields") or []:
            field = VersionField.from_snapshot(data)
            key = field.key or str(field.id)
            newest.setdefault(key, field)
            by_version[(version.id, key)] = field
    tagged: dict[str, list[str]] = {
        tag: [k for k, f in newest.items() if tag in (f.tags or []) and measures_metric(tag, f.type, f.config)]
        for tag in METRIC_TAG_TYPES
    }
    keys = sorted({k for ks in tagged.values() for k in ks})
    if filters.question_keys is not None:
        keys = [k for k in keys if k in set(filters.question_keys)]
    counts: list[dict[str, Any]] = []
    if keys and not units.none:
        counts, _ = repository.aggregate(
            db, organisation_id=form.organisation_id, form_id=form.id,
            group_by=["question_key", "form_version_id", "value"], measures=["count"], limit=5000,
            **{**_filter_args(filters, units, form), "question_keys": keys},
        )

    def answers(tag: str):
        wanted = set(tagged[tag])
        for row in counts:
            key = row["question_key"]
            if key not in wanted:
                continue
            field = by_version.get((row["form_version_id"], key)) or newest[key]
            # a version whose range doesn't fit the metric (NPS on 1-5) is left out
            if measures_metric(tag, field.type, field.config):
                # the answer key's direction is the newest one, like a regrade's
                reverse = read_question_scoring(newest[key].scoring).reverse
                yield field, row["value"], int(row["count"]), reverse

    result = Metrics()
    if tagged["nps"]:
        values: dict[str, int] = {}
        for _, value, count, _ in answers("nps"):
            values[value] = values.get(value, 0) + count
        groups = nps_groups(values)
        result.nps = NpsMetric(
            questions=len(tagged["nps"]),
            answers=groups["promoters"] + groups["passives"] + groups["detractors"], **groups,
        )
    for tag in ("csat", "ces"):
        if not tagged[tag]:
            continue
        total = good = 0
        positions = 0.0
        for field, value, count, reverse in answers(tag):
            position = _position(field, value, reverse=reverse)
            if position is None:
                continue
            total += count
            positions += position * count
            good += count if (position >= CSAT_FROM if tag == "csat" else position > CES_EASY_ABOVE) else 0
        if tag == "csat":
            result.csat = CsatMetric(
                questions=len(tagged[tag]), answers=total, satisfied=good, score=_percent(good, total),
            )
        else:
            result.ces = CesMetric(
                questions=len(tagged[tag]), answers=total, easy=good, easy_percent=_percent(good, total),
                score=round(1 + 6 * positions / total, 2) if total else None,
            )
    return result


# --- what results can be filtered by (T2.7.4) ------------------------------------


def filter_options(db: Session, *, employee: EmployeePrincipal, form_id: int) -> FilterOptions:
    form, units, _ = scope_of(db, employee=employee, form_id=form_id)
    if units is not None and not units:
        return FilterOptions(units=[], branches=[], employees=[])
    used, people = repository.subjects_of_form(
        db, organisation_id=employee.organisation_id, form_id=form.id,
        conditions=repository.submission_conditions(unit_ids=sorted(units) if units is not None else None),
    )
    every = {u.id: u for u in repository.units_of_organisation(db, organisation_id=employee.organisation_id)}
    above: set[int] = set()
    for unit_id in used:
        while unit_id in every and unit_id not in above:
            above.add(unit_id)
            unit_id = every[unit_id].parent_unit_id
    if units is not None:
        above &= units
    return FilterOptions(
        units=[FilterOption(id=u.id, name=u.name) for u in every.values() if u.id in above],
        branches=[
            FilterOption(id=u.id, name=u.name) for u in every.values() if u.id in used and u.type == "branch"
        ],
        employees=[FilterOption(id=i, name=name) for i, name in people],
    )


# --- export (T2.7.5) -------------------------------------------------------------

EXPORT_MAX_ROWS = 20000
EXPORT_BATCH = 500


def export(
    db: Session, *, employee: EmployeePrincipal, payload: ExportQuery, locale: str
) -> tuple[bytes, str, str]:
    """The responses the filters pick (finished ones, unless they name
    statuses), one row each, as (content, media type, file name)."""
    from modules.audit import service as audit

    from . import export as writer

    form, units, _ = _scope(db, employee=employee, form_id=payload.form_id, filters=payload.filters)
    filters = payload.filters
    if not filters.statuses:
        filters = filters.model_copy(update={"statuses": list(repository.FINISHED)})
    args = dict(
        organisation_id=employee.organisation_id, form_id=form.id,
        conditions=repository.submission_conditions(**submission_args(filters, units, form)),
    )
    nobody = units.none
    total = 0 if nobody else repository.count_submissions(db, **args)
    if total > EXPORT_MAX_ROWS:
        raise AppError(422, "results.export_too_many", max=EXPORT_MAX_ROWS, total=total)

    def batches():
        after = 0
        while not nobody:
            batch = repository.submissions_after(db, after_id=after, limit=EXPORT_BATCH, **args)
            if not batch:
                return
            yield from batch
            after = batch[-1].id

    from modules.forms.service import lookup_labeller

    content, media_type = writer.build(
        form, forms_repository.list_versions(db, form.id), batches(), locale=locale, format=payload.format,
        question_keys=filters.question_keys, labeller=lookup_labeller(db, form.organisation_id, locale),
    )
    # respondents' details leave the app: who exported what is kept
    audit.record(db, "form.results_exported", entity=form, data={
        "format": payload.format, "responses": total,
        "filters": sorted(payload.filters.model_dump(exclude_none=True, exclude_defaults=True)),
    })
    db.commit()
    return content, media_type, f"results-form-{form.id}.{payload.format}"
