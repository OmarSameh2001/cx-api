import hmac
from dataclasses import dataclass, field as dataclass_field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Iterable, Optional

from sqlalchemy.orm import Session

from common import i18n
from common.db_scope import organisation_scope
from common.errors import AppError
from config import FormsEnv, GradingEnv
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal, Principal
from modules.employees import repository as employees_repository
from modules.events import service as events
from modules.forms import access as form_access
from modules.forms import behaviour
from modules.forms import repository as forms_repository
from modules.forms.dto import (
    read_feedback,
    AUTO_GRADABLE_TYPES,
    DISPLAY_TYPES,
    KEYED_GRID_TYPES,
    MANUAL_TYPES,
    POINT_TYPES,
    EndingScreen,
    FormScoring,
    default_points,
    is_scored as forms_is_scored,
    parse_grid_key,
    parse_ranking_key,
    read_config,
    read_question_scoring,
    read_scoring,
    read_text_scoring,
    respondent_config,
    split_choices,
)
from modules.forms.model import Form, FormField
from modules.forms import logic
from modules.forms.logic import Path
from modules.forms.service import as_answered, published
from modules.notifications import service as notifications
from modules.results import repository as results_repository
from modules.results import service as results_service
from modules.results.dto import ResultsFilters
from modules.units import repository as units_repository

from . import receipt, repository
from . import subject as subjects
from . import text_grading
from .answer_rules import (
    NOT_APPLICABLE,
    as_number,
    file_items,
    is_incomplete,
    tidy_answer,
    validate_answer_values,
)
from .dto import (
    BulkGradeResult,
    BulkGrading,
    BulkGradingResponse,
    DecisionRead,
    GradingUpdate,
    QuestionGrade,
    ScoreOverride,
    ReviewRead,
    ReviewUpdate,
    SubmissionDetail,
    SubmissionDetailField,
    SubmissionDetailSection,
    SubmissionRead,
)
from .model import Submission

if TYPE_CHECKING:
    from modules.workflow_tasks.repository import SenderDecision


GRACE = timedelta(seconds=30)
# finished submissions: the only ones that are graded
FINALIZED = ("submitted", "late")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def is_scored(form) -> bool:
    """Exams always are; a questionnaire when its "scored" switch is on (T2.4.1)."""
    return forms_is_scored(form.type, getattr(form, "scoring", None))


def grade_kind(field) -> Optional[str]:
    """How a question earns its weight: "key" (compared with the answer
    key), "points" (where the answer sits on its scale, T2.4.2), "manual"
    (by a grader, T2.4.6), or None when it isn't graded: no weight, or a
    type nothing can mark."""
    if field.type in DISPLAY_TYPES or not field.score_weight:
        return None
    if field.type in AUTO_GRADABLE_TYPES:
        return "key"
    if field.type == "text":
        # scored against its accepted answers or its reference answer, or
        # by hand without either
        accepted = read_text_scoring(getattr(field, "scoring", None)).accepted
        return "key" if field.right_answer or accepted else "manual"
    if field.type in KEYED_GRID_TYPES:
        # each row against its correct column(s) (T2.10.5)
        return "key" if parse_grid_key(field.type, field.right_answer) else None
    if field.type == "ranking":
        # against the right order (T2.10.9)
        return "key" if parse_ranking_key(field.type, field.right_answer) else None
    if field.type in POINT_TYPES:
        return "points"
    if field.type in MANUAL_TYPES:
        return "manual"
    return None


def _score_is_final(submission: Submission) -> bool:
    """The form is scored, and no answer is waiting for a grader or the total
    was set by hand, which no later grade changes."""
    scores = submission.scores or {}
    return bool(scores.get("scored")) and (not scores.get("pending") or bool(scores.get("overridden")))


def emit_submission_event(
    db: Session, event_type: str, submission: Submission, *, organisation_id: Optional[int]
) -> None:
    """Adds the event to the caller's transaction (no commit). The submission
    must have its id (flush first when it's new)."""
    events.emit(
        db,
        event_type,
        aggregate_type="submission",
        aggregate_id=submission.id,
        organisation_id=organisation_id,
        payload={
            "submission_id": submission.id,
            "form_id": submission.form_id,
            "user_id": submission.user_id,
            "customer_id": submission.customer_id,
            "attempt_number": submission.attempt_number,
            "status": submission.status,
            "score": submission.score,
            # who and which branch it is about (T2.5.1): workflows route on these
            "subject_employee_id": submission.subject_employee_id,
            "subject_unit_id": submission.subject_unit_id,
        },
    )


def emit_finalized_events(db: Session, submission: Submission, form: Form) -> None:
    """submitted or late, plus graded when the form is scored and its score
    is final (answers graded by hand send graded once a grader finishes)."""
    emit_submission_event(db, f"submission.{submission.status}", submission,
                          organisation_id=form.organisation_id)
    if _score_is_final(submission):
        emit_submission_event(db, "submission.graded", submission,
                              organisation_id=form.organisation_id)


def resolve_file_answers(
    db: Session, form: Form, answers: dict[str, Any], *, actor, submission_id: Optional[int]
) -> tuple[dict[str, Any], list]:
    """Checks every file answer against the file service and swaps it for
    the stored form {file_id, name, content_type, size}. Returns the answers
    and the files they use (attach them once the submission has an id)."""
    from modules.files import service as files

    out = dict(answers)
    used = []
    # one file, or a list of them (T2.10.6)
    file_answers = [
        (field, out.get(str(field.id)))
        for field in form.fields
        if field.type == "file" and isinstance(out.get(str(field.id)), (dict, list))
    ]
    preloaded = files.load_answer_files(
        db, [item for _, value in file_answers for item in file_items(value) if isinstance(item, dict)],
    )
    for field, value in file_answers:
        stored_items = []
        for item in file_items(value):
            file, stored = files.resolve_answer_file(
                db, form_id=form.id, organisation_id=form.organisation_id, field_id=field.id,
                value=item, actor=actor, submission_id=submission_id, preloaded=preloaded,
            )
            stored_items.append(stored)
            used.append(file)
        out[str(field.id)] = stored_items if isinstance(value, list) else stored_items[0]
    return out, used


def resolve_keeping_stored(
    db: Session, form: Form, answers: dict[str, Any], *, stored: Optional[dict[str, Any]], actor,
    submission_id: int,
) -> tuple[dict[str, Any], list]:
    """resolve_file_answers for a submission that already has answers: a file
    answer sent back as stored (same file, no upload token) is kept as it is.
    A public respondent can't prove a stored file is theirs again, since its
    token was only handed out at upload."""
    from modules.files import repository as files_repository

    stored = stored or {}
    file_ids = {str(f.id) for f in form.fields if f.type == "file"}
    # per answer: the positions of files sent back as stored (same file, no token)
    kept: dict[str, dict[int, dict]] = {}
    for k, v in answers.items():
        if k not in file_ids or not isinstance(v, (dict, list)):
            continue
        before = {
            item.get("file_id"): item for item in file_items(stored.get(k)) if isinstance(item, dict)
        }
        same = {
            i: before[item["file_id"]]
            for i, item in enumerate(file_items(v))
            if isinstance(item, dict) and "token" not in item and item.get("file_id") in before
        }
        if same:
            kept[k] = same
    # the rest goes through the file service, as new uploads
    fresh = {}
    for k, v in answers.items():
        if k not in kept:
            fresh[k] = v
        elif isinstance(v, list):
            fresh[k] = [item for i, item in enumerate(v) if i not in kept[k]]
    out, used = resolve_file_answers(db, form, fresh, actor=actor, submission_id=submission_id)
    if kept:
        attached = {f.id: f for f in files_repository.attached_files(db, "submission", [submission_id])}
        titles = {str(f.id): f.question for f in form.fields}
        for k, same in kept.items():
            for item in same.values():
                file = attached.get(item["file_id"])
                if file is None:
                    raise AppError(422, "submissions.answer_file_gone", question=titles.get(k) or k)
                used.append(file)
            if isinstance(answers[k], list):
                # back in the order sent: kept files where they were, new ones between
                new_items = iter(out.get(k) or [])
                out[k] = [same[i] if i in same else next(new_items) for i in range(len(answers[k]))]
            else:
                out[k] = same[0]
    return out, used


def attach_answer_files(db: Session, submission: Submission, used: list, form: Form) -> None:
    """Attaches the files the answers use; files this submission no longer
    uses (replaced or removed answers) are deleted. No commit."""
    from modules.files import repository as files_repository
    from modules.files import service as files

    if not used and not any(f.type == "file" for f in form.fields):
        return
    keep = {f.id for f in used}
    for file in used:
        files.attach(db, file, attached_type="submission", attached_id=submission.id)
    for file in files_repository.attached_files(db, "submission", [submission.id]):
        if file.id not in keep:
            files.discard(db, file)


def _normalize_multi(value: Any, options: Optional[list[str]] = None) -> set[str]:
    if value is None:
        return set()
    if isinstance(value, str):
        return set(split_choices(value, options))
    if isinstance(value, (list, tuple, set)):
        return {str(v).strip() for v in value if str(v).strip()}
    return {str(value).strip()}


def check_lookup_answers(db: Session, form, answers: dict[str, Any]) -> None:
    """Branch and answer-list pickers' answers are the form's own
    organisation's (T2.10.10), and a branch is an active one; a city that
    follows an earlier country question is one of that country's. Countries,
    and cities of a fixed country, were checked with the other answers
    (answer_rules). On submit and on every edit."""
    from common.i18n import Phrase
    from common.services import places
    from modules.forms.dto import branch_id_of
    from modules.lookup_lists import service as lookup_lists
    from modules.units import repository as units_repository

    by_key = {f.key: f for f in form.fields if getattr(f, "key", None)}
    for f in form.fields:
        value = answers.get(str(f.id))
        if f.type != "lookup" or not isinstance(value, str) or not value:
            continue
        config = read_config("lookup", f.config)
        if config is None or config.source == "country":
            continue
        if config.source == "city":
            if not config.country_key:
                continue
            country_field = by_key.get(config.country_key)
            country = answers.get(str(country_field.id)) if country_field is not None else None
            ok = isinstance(country, str) and places.is_country(country) and places.is_city(value, country)
        elif config.source == "branch":
            unit_id = branch_id_of(value)
            unit = units_repository.get_unit(db, unit_id) if unit_id is not None else None
            ok = (unit is not None and unit.organisation_id == form.organisation_id and unit.type == "branch"
                  and unit.is_active)
        else:
            ok = value in {i["code"] for i in lookup_lists.items_of(db, config.list_id, form.organisation_id)}
        if not ok:
            raise AppError(422, "submissions.answer_invalid", question=f.question, problem=Phrase("submissions.problem_option"))


def _grid_fraction(field: FormField, answer: Any) -> float:
    """The share of a grid's keyed rows answered right; every keyed row
    counts the same."""
    key = parse_grid_key(field.type, field.right_answer) or {}
    if not key or not isinstance(answer, dict):
        return 0.0
    right = 0
    for row, wanted in key.items():
        given = answer.get(row)
        if field.type == "checkbox_grid":
            want = {wanted} if isinstance(wanted, str) else set(wanted or [])
            got = {given} if isinstance(given, str) else set(given) if isinstance(given, list) else set()
            right += want == got
        else:
            right += isinstance(given, str) and given == wanted
    return right / len(key)


def _ranking_fraction(field: FormField, answer: Any) -> float:
    """How close a ranking is to its key. A full ranking: 1 minus its
    footrule distance (how far each option is from its right place) over the
    largest an order of that many can have. A top-N ranking: the share of
    places right."""
    key = parse_ranking_key(field.type, field.right_answer) or []
    given = [a for a in answer if isinstance(a, str)] if isinstance(answer, list) else []
    if not key or not given:
        return 0.0
    if len(key) < len(field.options or []):
        return sum(1 for i, k in enumerate(key) if i < len(given) and given[i] == k) / len(key)
    n = len(key)
    place = {option: i for i, option in enumerate(given)}
    distance = sum(abs(place.get(option, n) - i) for i, option in enumerate(key))
    most = n * n // 2
    return max(0.0, 1 - distance / most) if most else 1.0


def same_text(a: str, b: str) -> bool:
    """Two short answers say the same thing as written: case, spaces and
    the ways Arabic letters and digits are typed aside (T2.10.5)."""
    from common.services.text_scoring.normalise import normalise

    def tidy(text: str) -> str:
        return " ".join(normalise(text).split())

    return tidy(a) == tidy(b)


def _correctness_fraction(field: FormField, answer: Any) -> float:
    if field.type in KEYED_GRID_TYPES:
        return _grid_fraction(field, answer)
    if field.type == "ranking":
        return _ranking_fraction(field, answer)
    if field.right_answer is None:
        return 0.0
    if field.type == "multi_choice":
        options = field.options or []
        return 1.0 if _normalize_multi(answer, options) == _normalize_multi(field.right_answer, options) else 0.0
    if field.type == "boolean":
        return 1.0 if str(answer).strip().lower() == field.right_answer.strip().lower() else 0.0
    if field.type in ("single_choice", "dropdown"):
        return 1.0 if str(answer).strip() == field.right_answer.strip() else 0.0
    return 0.0


def _required_missing(field: FormField, answers: dict[str, Any], path: Optional[Path] = None) -> bool:
    """A question is required when it says so, or (T2.11.14) when its
    required_if rule holds on this path."""
    if field.type in DISPLAY_TYPES:
        return False
    if not field.is_required and not (path is not None and field.id in path.required):
        return False
    return is_incomplete(field, answers.get(str(field.id)))


def path_of(
    form: Form, answers: Optional[dict[str, Any]], hidden: Optional[dict[str, Any]] = None,
    respondent: Optional[dict[str, Any]] = None,
) -> Path:
    """Where these answers lead (E2.3): the sections visited and the
    questions shown. The browser works out the same path (utils/form/logic.ts).
    `respondent` is the signed-in respondent's unit and role (T2.11.13), from
    their token (see respondent_of); None for public links."""
    return logic.walk(form, answers or {}, hidden, respondent)


def respondent_of(submission: Submission) -> Optional[dict[str, Any]]:
    """The unit and role rules read for this attempt, as the server took them
    from the respondent's token when it started (kept with the attempt so a
    later regrade or edit reads the same values). None when it has none."""
    order = submission.question_order
    respondent = order.get("respondent") if isinstance(order, dict) else None
    return respondent if isinstance(respondent, dict) else None


def respondent_snapshot(view: Form, principal: Principal) -> Optional[dict[str, int]]:
    """What to keep of a signed-in respondent for the rules that read their
    unit or role: from the token only, and only when the form's rules read
    them. Customers and public respondents have neither."""
    if not isinstance(principal, EmployeePrincipal) or not logic.reads_respondent(view):
        return None
    values = {"unit": principal.unit_id, "role": principal.role_id}
    return {k: v for k, v in values.items() if v is not None} or None


def _prune_to_path(
    form: Form, answers: dict[str, Any], path: Optional[Path]
) -> dict[str, Any]:
    """Keep only answers to the form's current questions that the
    respondent's path showed, tidied as they are stored. A draft can outlive
    a structural edit, so answers to removed fields are dropped too."""
    keep = _answerable_ids(form) - logic.not_shown_ids(form, path)
    fields = {str(f.id): f for f in form.fields}
    return {k: tidy_answer(fields[k], v) for k, v in answers.items() if k in keep}


def _answerable_ids(form: Form) -> set[str]:
    """Answer keys of the questions; display blocks take no answer."""
    return {str(f.id) for f in form.fields if f.type not in DISPLAY_TYPES}


def _validate_required(
    form: Form, answers: dict[str, Any], path: Optional[Path] = None
) -> None:
    """Required questions the path showed must be answered; skipped and
    hidden ones needn't be."""
    not_shown = logic.not_shown_ids(form, path)
    for field in form.fields:
        if str(field.id) in not_shown:
            continue
        if _required_missing(field, answers, path):
            raise AppError(422, "submissions.field_required", question=field.question)


@dataclass
class Grade:
    """A submission's score and how it was reached (E1.6, E2.4)."""
    total: float  # 0-100: the final score, the grader's override when there is one
    # sections that count: {"id", "score" 0-100, "weight", "passed" when it has a pass mark}
    sections: list[dict[str, Any]] = dataclass_field(default_factory=list)
    # graded questions that count: field id -> (earned, possible)
    questions: dict[int, tuple[float, float]] = dataclass_field(default_factory=dict)
    # False: a questionnaire with scoring off (its total is 0 and means nothing)
    scored: bool = True
    # the score worked out from the answers, before any override
    computed: Optional[float] = None
    overridden: bool = False
    # the grade band reached and pass/fail (T2.4.4); None while answers
    # await a grader, or when the form has no bands or pass mark
    band: Optional[str] = None
    passed: Optional[bool] = None
    # answered questions a grader hasn't marked yet: left out of the score
    pending: list[int] = dataclass_field(default_factory=list)
    # questions whose points a grader entered
    manual: list[int] = dataclass_field(default_factory=list)
    # short written answers marked against a reference, by field id (T2.8.2)
    text: dict[int, text_grading.TextMark] = dataclass_field(default_factory=dict)

    def as_json(self, form: Form) -> dict[str, Any]:
        if not self.scored:
            return {"total": self.total, "sections": [], "questions": [], "scored": False}
        keys = {f.id: f.key for f in form.fields}
        data = {
            "total": self.total,
            "sections": self.sections,
            "questions": [
                {"field_id": fid, "key": keys.get(fid), "score": earned, "max": possible}
                for fid, (earned, possible) in self.questions.items()
            ],
            "scored": True,
            "computed": self.computed,
            "overridden": self.overridden,
            "band": self.band,
            "passed": self.passed,
            "pending": self.pending,
            "manual": self.manual,
        }
        if self.text:
            # which grader gave each mark, and what it noticed (reviewers only)
            data["text"] = {str(fid): m.as_json() for fid, m in self.text.items()}
        return data


# an answer that counts neither way: a scale's "not applicable"
_NOT_APPLICABLE = object()


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip()) or value == [] or value == {}


def _points_share(field, answer: Any, rules: FormScoring) -> Any:
    """The share (0-1) of a scale, rating, NPS or Likert question's weight an
    answer earns: its points over the most points (T2.4.2). A reversed
    question (or Likert row) scores from the other end."""
    defaults = default_points(field.type, field.config)
    if not defaults:
        return 0.0
    scoring = read_question_scoring(field.scoring)
    # points set for a different number of answers no longer fit: the defaults
    points = scoring.points if scoring.points and len(scoring.points) == len(defaults) else defaults
    top = max(points)
    if top <= 0:
        return 0.0

    def share(index: int, reverse: bool) -> float:
        return points[len(points) - 1 - index if reverse else index] / top

    if field.type == "likert":
        config = read_config(field.type, field.config)
        if config is None or not isinstance(answer, dict):
            return 0.0
        reversed_rows = set(scoring.reverse_rows)
        shares = []
        for row in config.rows:
            column = answer.get(row)
            if isinstance(column, str) and column in config.columns:
                shares.append(share(config.columns.index(column), scoring.reverse != (row in reversed_rows)))
            elif rules.unanswered == "zero":
                # a statement left blank counts like a question left blank
                shares.append(0.0)
        return sum(shares) / len(shares) if shares else 0.0
    if field.type == "scale" and answer == NOT_APPLICABLE:
        return _NOT_APPLICABLE
    number = as_number(answer)
    if number is None or number != int(number):
        return 0.0
    if field.type == "scale":
        config = read_config(field.type, field.config)
        low = config.min if config is not None else 1
    else:
        low = 0 if field.type == "nps" else 1
    index = int(number) - low
    if not 0 <= index < len(points):
        return 0.0
    return share(index, scoring.reverse)


def _entered_points(entry: Any, weight: float) -> Optional[float]:
    """A grader's points for a question (submissions.grading), kept within its weight."""
    if not isinstance(entry, dict):
        return None
    points = entry.get("points")
    if isinstance(points, bool) or not isinstance(points, (int, float)):
        return None
    return min(max(float(points), 0.0), weight)


def _override_score(grading: Optional[dict[str, Any]]) -> Optional[float]:
    override = (grading or {}).get("override")
    score = override.get("score") if isinstance(override, dict) else None
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        return None
    return min(max(float(score), 0.0), 100.0)


def _rounded(value: float, decimals: Optional[int]) -> float:
    return round(value, decimals) if decimals is not None else value


def _band(rules: FormScoring, score: float) -> Optional[str]:
    reached = [b.label for b in rules.bands if score >= b.min_score - 1e-9]
    return reached[-1] if reached else None


def _passed(rules: FormScoring, score: float, sections: list[dict], *, overridden: bool) -> Optional[bool]:
    """Pass at the total's mark and at each section's own (T2.4.4). An
    override is the grader's verdict on the total, so section marks don't
    apply to it. None: the form sets no pass mark."""
    counted = [] if overridden else [s for s in sections if "passed" in s]
    if rules.pass_mark is None and not counted:
        return None
    ok = rules.pass_mark is None or score >= rules.pass_mark - 1e-9
    return ok and all(s["passed"] for s in counted)


def grade(
    form: Form, answers: dict[str, Any], visited: Optional[set[int]] = None,
    shown: Optional[set[int]] = None, grading: Optional[dict[str, Any]] = None,
    kept: Optional[dict[int, text_grading.TextMark]] = None,
) -> Grade:
    """The score over the sections `visited` and the questions `shown`
    (None: all), by the form's scoring config (the version answered).

    Each graded question earns a share of its weight (grade_kind). The
    config says how gaps count (T2.4.5): a question shown but left blank, one
    hidden by a rule or on a skipped section, and a "not applicable" answer
    each count as 0 ("zero") or not at all ("exclude"). `grading` is what
    graders entered (Submission.grading): points that replace a question's
    own, and an override of the total. `kept` are the marks of written
    answers that stand as they are (_kept_marks)."""
    if not is_scored(form):
        return Grade(total=0.0, scored=False)
    rules = read_scoring(getattr(form, "scoring", None))
    entered = (grading or {}).get("questions") or {}
    section_ids = {s["id"] for s in form.sections or []}

    questions: dict[int, tuple[float, float]] = {}
    pending: list[int] = []
    manual: list[int] = []
    text: dict[int, text_grading.TextMark] = {}
    policy: Optional[text_grading.MismatchPolicy] = None
    for f in form.fields:
        kind = grade_kind(f)
        # with sections, a question outside them is in none to count toward
        if kind is None or (section_ids and f.section_id not in section_ids):
            continue
        weight = f.score_weight
        on_path = (shown is None or f.id in shown) and (
            visited is None or not section_ids or f.section_id in visited
        )
        if not on_path:
            if rules.hidden == "zero":
                questions[f.id] = (0.0, weight)
            continue
        points = _entered_points(entered.get(str(f.id)), weight)
        if points is not None:
            questions[f.id] = (points, weight)
            manual.append(f.id)
            # its own mark, for when the grader takes theirs back
            if kept and f.id in kept:
                text[f.id] = kept[f.id]
            continue
        answer = answers.get(str(f.id))
        if _is_blank(answer):
            if rules.unanswered == "zero":
                questions[f.id] = (0.0, weight)
            continue
        if kind == "manual":
            pending.append(f.id)
            continue
        # questions worth nothing never get here: marking a text answer runs
        # the similarity model
        accepted = read_text_scoring(getattr(f, "scoring", None)).accepted if f.type == "text" else []
        if accepted:
            # Google Forms' accepted answers: right or wrong as written
            share = 1.0 if any(same_text(str(answer), a) for a in accepted) else 0.0
            questions[f.id] = (weight * share, weight)
            continue
        if f.type == "text":
            found = (kept or {}).get(f.id)
            if found is None:
                policy = policy or text_grading.policy_for(form.organisation_id)
                found = text_grading.mark(str(answer), f.right_answer, policy)
            text[f.id] = found
            if found.share is None:
                pending.append(f.id)
            else:
                questions[f.id] = (weight * found.share, weight)
            continue
        share = _correctness_fraction(f, answer) if kind == "key" else _points_share(f, answer, rules)
        if share is _NOT_APPLICABLE:
            if rules.not_applicable == "zero":
                questions[f.id] = (0.0, weight)
            continue
        questions[f.id] = (weight * share, weight)

    breakdown: list[dict[str, Any]] = []
    if not section_ids:
        possible = sum(p for _, p in questions.values())
        computed = sum(e for e, _ in questions.values()) / possible * 100 if possible else 0.0
    else:
        # only sections with something to grade share the weight, so a
        # section without graded questions can't cap the score below 100
        by_section: dict[int, list[tuple[float, float]]] = {}
        for f in form.fields:
            if f.id in questions:
                by_section.setdefault(f.section_id, []).append(questions[f.id])
        sections = [s for s in form.sections if sum(p for _, p in by_section.get(s["id"], [])) > 0]
        total_sw = sum(s.get("score_weight", 1.0) for s in sections)
        marks = {m.section_id: m.min_score for m in rules.section_pass_marks}
        weighted = 0.0
        for section in sections:
            rows = by_section[section["id"]]
            score = sum(e for e, _ in rows) / sum(p for _, p in rows) * 100
            weight = section.get("score_weight", 1.0)
            weighted += weight * score
            entry = {"id": section["id"], "score": _rounded(score, rules.decimals), "weight": weight}
            if section["id"] in marks:
                entry["passed"] = entry["score"] >= marks[section["id"]] - 1e-9
            breakdown.append(entry)
        # one division at the end: (50 + 100 + 0) / 3 is 50, where adding
        # thirds of each leaves 49.99999999999999
        computed = weighted / total_sw if total_sw else 0.0
    computed = _rounded(computed, rules.decimals)

    override = _override_score(grading)
    overridden = override is not None
    total = _rounded(override, rules.decimals) if overridden else computed
    # a band or a verdict on a score still missing answers would mislead
    final = overridden or not pending
    return Grade(
        total=total, sections=breakdown, questions=questions, computed=computed, overridden=overridden,
        band=_band(rules, total) if final else None,
        passed=_passed(rules, total, breakdown, overridden=overridden) if final else None,
        pending=pending, manual=manual, text=text,
    )


def _score(
    form: Form, answers: dict[str, Any], visited: Optional[set[int]] = None
) -> float:
    return grade(form, answers, visited).total


def grade_path(
    form: Form, answers: dict[str, Any], path: Path, grading: Optional[dict[str, Any]] = None,
    kept: Optional[dict[int, text_grading.TextMark]] = None,
) -> Grade:
    return grade(form, answers, path.visited, path.shown, grading, kept)


def _kept_marks(
    submission: Submission, form: Form, answers: dict[str, Any],
) -> dict[int, text_grading.TextMark]:
    """The marks of the written answers that are the same in `answers` as in
    the stored ones. Only a regrade marks those again, with today's grader:
    saving a grader's points or an edit elsewhere must not change them."""
    scores = submission.scores or {}
    if not scores.get("scored"):
        return {}
    before = submission.answers or {}
    stored = scores.get("text") or {}
    # scores from before marks were stored with their grader
    points = {q.get("field_id"): q for q in scores.get("questions") or []}
    manual = set(scores.get("manual") or [])
    marks: dict[int, text_grading.TextMark] = {}
    for f in form.fields:
        key = str(f.id)
        if f.type != "text" or not f.right_answer or _is_blank(answers.get(key)) or before.get(key) != answers.get(key):
            continue
        if key in stored:
            found = text_grading.read_mark(stored[key])
            if found is not None:
                marks[f.id] = found
        elif f.id in points and f.id not in manual and (points[f.id].get("max") or 0) > 0:
            share = points[f.id]["score"] / points[f.id]["max"]
            marks[f.id] = text_grading.TextMark(share=min(1.0, max(0.0, share)), grader=text_grading.UNVERSIONED)
    return marks


def _unit_of(principal: Optional[Principal]) -> Optional[int]:
    """The unit a signed-in employee's answers count under (see SubmissionValue)."""
    return principal.unit_id if isinstance(principal, EmployeePrincipal) else None


def record_results(
    db: Session, submission: Submission, form: Form, result: Grade, *, unit_id: Optional[int]
) -> None:
    """Score, breakdown and one row per answer for a submission just
    finalized. The submission needs its id. No commit."""
    submission.score = result.total
    submission.scores = result.as_json(form)
    results_service.add_values(db, submission, form, result.questions, unit_id=unit_id)


def is_legacy_score(submission: Submission) -> bool:
    """A score kept from older rules: a regrade without update_score found
    it differs and left it without a breakdown (E1.6). It stays as it is."""
    return submission.score is not None and submission.scores is None


def regrade_submission(
    db: Session, submission: Submission, *, update_score: bool, keep_legacy: bool = False,
) -> str:
    """Grades a finished submission again from its stored answers and what
    graders entered, against the version it answered, and rewrites its
    answer rows. No commit.

    With update_score=False the stored score is kept: when the grade comes
    out different (older submissions were scored by older rules) the
    breakdown is left unset rather than contradict the score. keep_legacy
    does the same for scores already kept that way, so a regrade of a form
    (T2.4.7) leaves them alone. Returns "same", "changed" (score updated) or
    "differs" (kept)."""
    if keep_legacy and is_legacy_score(submission):
        update_score = False
    form = as_answered(submission)
    answers = submission.answers or {}
    # only an update of the score marks written answers again: otherwise the
    # rows would take marks the score doesn't have
    result = grade_path(
        form, answers, path_of(form, answers, submission.hidden_fields, respondent_of(submission)), submission.grading,
        None if update_score else _kept_marks(submission, form, answers),
    )
    if any(m.flag == text_grading.UNAVAILABLE for m in result.text.values()):
        # a finished score must not go back to waiting: the job tries again
        raise text_grading.ModelUnavailable("the grading model is needed to regrade")
    results_service.replace_values(db, submission, form, result.questions, unit_id=counted_unit(db, submission))
    same = submission.score is not None and abs(submission.score - result.total) < 1e-9
    if not same and update_score:
        audit.record(
            db, "submission.score_changed", entity_type="submission", entity_id=submission.id,
            organisation_id=submission.form.organisation_id,
            changes={"score": [submission.score, result.total]},
            data={"form_id": submission.form_id, "version_id": submission.form_version_id},
        )
    if same or update_score:
        submission.score = result.total
        submission.scores = result.as_json(form)
        return "same" if same else "changed"
    submission.scores = None
    return "differs"


def retry_text_grading(db: Session) -> dict[str, int]:
    """Marks the written answers the model couldn't be reached for when they
    came in (T2.8.2), each submission in its own transaction. Everything else
    in them stays as it is."""
    counts = {"graded": 0, "waiting": 0}
    since = _now() - timedelta(days=GradingEnv.GRADING_RETRY_DAYS)
    for submission_id in repository.waiting_for_the_model(
        db, since=since, limit=GradingEnv.GRADING_RETRY_BATCH_SIZE,
    ):
        submission = repository.lock_finalized(db, submission_id)
        if submission is None or submission.form is None:
            db.rollback()
            continue
        with organisation_scope(db, submission.form.organisation_id):
            form = as_answered(submission)
            answers = submission.answers or {}
            was_final = _score_is_final(submission)
            before = submission.score
            result = grade_path(
                form, answers, path_of(form, answers, submission.hidden_fields, respondent_of(submission)), submission.grading,
                _kept_marks(submission, form, answers),
            )
            if any(m.flag == text_grading.UNAVAILABLE for m in result.text.values()):
                # still no model: the rest would only wait for it too
                db.rollback()
                counts["waiting"] += 1
                break
            submission.score = result.total
            submission.scores = result.as_json(form)
            results_service.replace_values(db, submission, form, result.questions, unit_id=counted_unit(db, submission))
            if before != result.total:
                audit.record(
                    db, "submission.score_changed", entity_type="submission", entity_id=submission.id,
                    organisation_id=form.organisation_id, changes={"score": [before, result.total]},
                    data={"form_id": submission.form_id, "version_id": submission.form_version_id,
                          "reason": "text_retry"},
                )
            if not was_final and _score_is_final(submission):
                emit_submission_event(db, "submission.graded", submission, organisation_id=form.organisation_id)
            db.commit()
            counts["graded"] += 1
    return counts


def rebuild_results(
    db: Session, *, form_id: Optional[int] = None, update_score: bool = False,
    keep_legacy: bool = False, batch_size: int = 200,
) -> dict[str, int]:
    """Regrades every finished submission (of one form, or all), committing
    each batch. Safe to run again: each run rewrites the same rows."""
    counts = {"same": 0, "changed": 0, "differs": 0}
    after = 0
    while True:
        batch = repository.finalized_after(db, after_id=after, form_id=form_id, limit=batch_size)
        if not batch:
            return counts
        for submission in batch:
            outcome = regrade_submission(db, submission, update_score=update_score, keep_legacy=keep_legacy)
            counts[outcome] += 1
        after = batch[-1].id
        db.commit()


def counted_unit(db: Session, submission: Submission) -> Optional[int]:
    """The unit a finished submission's answers count under, in the same order
    as the lists and results (results.repository._counted_unit): the branch it
    is about (T2.5.1), else the one its rows were stored with, else (no rows
    yet) the respondent's own. Someone who changes unit leaves their answers
    where they gave them."""
    if submission.subject_unit_id is not None:
        return submission.subject_unit_id
    unit_id = results_service.unit_of(db, submission.id)
    if unit_id is None and submission.employee is not None:
        unit_id = submission.employee.unit_id
    return unit_id


def in_reviewer_units(db: Session, submission: Submission, principal: Principal) -> bool:
    """M5: a reviewer who isn't an admin, nor the form's creator, sees and
    acts on only the responses counted under their units, as their results
    are limited (E1.6). A respondent's own response is theirs anywhere."""
    if not isinstance(principal, EmployeePrincipal) or is_owner(submission, principal):
        return True
    return _reviews_its_unit(db, submission, principal)


def _reviews_its_unit(db: Session, submission: Submission, principal: EmployeePrincipal) -> bool:
    if results_service.reviews_whole_organisation(principal, submission.form):
        return True
    unit = counted_unit(db, submission)
    return unit is not None and unit in results_service.visible_units(principal)


def ensure_in_reviewer_units(db: Session, submission: Submission, principal: Principal) -> None:
    """Another unit's response is reported missing, like another organisation's."""
    if not in_reviewer_units(db, submission, principal):
        raise AppError(404, "submissions.not_found")


def reviewer_conditions(principal: EmployeePrincipal, form: Optional[Form] = None) -> list[Any]:
    """in_reviewer_units as conditions for a list a reviewer sees (none: no limit)."""
    if results_service.reviews_whole_organisation(principal, form):
        return []
    return [repository.in_units_or_forms_of(results_service.visible_units(principal), principal.id)]


def is_kept_from_subject(db: Session, submission: Submission, employee: EmployeePrincipal) -> bool:
    """It is about the caller, who neither sent it nor may review it: nothing
    else may tell them that it exists, such as its workflow."""
    return submission.subject_employee_id == employee.id and not is_owner(submission, employee) and not (
        form_access.can_review(employee, submission.form) and _reviews_its_unit(db, submission, employee)
    )


def kept_from_subject(employee: EmployeePrincipal) -> Optional[Any]:
    """The same for a list: the ids of those responses, as a query. None for
    an admin, who reviews everything. One they sent anonymously is among them:
    only their own token tells whose it is, which a query can't ask."""
    if employee.is_admin:
        return None
    return repository.kept_from_subject(
        employee.id, employee.organisation_id, every_form=form_access.can_review_all(employee),
        conditions=reviewer_conditions(employee),
    )


def _ensure_submitter_allowed(form: Form, principal_type: str) -> None:
    if not form.is_active:
        raise AppError(409, "public_forms.closed")
    if form.is_archived:
        raise AppError(409, "submissions.form_archived")
    if principal_type not in (form.submitter_type or []):
        raise AppError(403, "submissions.submitter_not_allowed", principal_type=principal_type)


def _ensure_user_can_access_form(form: Form, principal: Principal) -> None:
    """Unit-targeting check. Customers have no unit; if the form is unit-targeted,
    customers see only forms with empty/null assigned_to_units."""
    if isinstance(principal, EmployeePrincipal):
        if form.organisation_id != principal.organisation_id:
            raise AppError(404, "forms.not_found")
        assigned = form.assigned_to_units or []
        if not assigned:
            return
        unit_ids = set(principal.assigned_unit_ids or [])
        if principal.unit_id is not None:
            unit_ids.add(principal.unit_id)
        if not (unit_ids & set(assigned)):
            raise AppError(403, "submissions.not_your_unit")
    else:
        # customer: no unit gating, only submitter_type gates them
        if form.assigned_to_units:
            raise AppError(403, "submissions.not_assigned")


def ensure_can_answer(db: Session, form: Form, employee: EmployeePrincipal) -> None:
    """An employee may answer this form: it is open to employees and to their
    units. What a respondent may ask about a form's questions (picker
    options) before or while answering it. While they answer it because a
    workflow asked them, that stands in for their unit (E4.1)."""
    from modules.workflow_tasks import repository as tasks_repository

    _ensure_submitter_allowed(form, "employee")
    try:
        _ensure_user_can_access_form(form, employee)
    except AppError:
        if not tasks_repository.is_answering(db, form.id, employee.id, employee.organisation_id, _now()):
            raise


def _principal_ids(principal: Principal) -> tuple[Optional[int], Optional[int]]:
    """Return (user_id, customer_id) tuple for the principal."""
    if principal.principal == "employee":
        return principal.id, None
    return None, principal.id


def _load(db: Session, submission_id: int, principal: Principal, *, lock: bool = False) -> Submission:
    """The submission, or 404 when it doesn't exist or belongs to another
    organisation's form, checked before anything else so the answer never
    shows whether it exists there. `lock`: the caller is about to change it."""
    if lock:
        repository.lock_submission(db, submission_id)
    submission = repository.get_submission(db, submission_id)
    if submission is None:
        raise AppError(404, "submissions.not_found")
    if isinstance(principal, EmployeePrincipal):
        form = submission.form
        if form is None or form.organisation_id != principal.organisation_id:
            raise AppError(404, "submissions.not_found")
    return submission


def _anonymous_key(form_id: int, principal: Principal) -> str:
    return behaviour.respondent_key(form_id, principal.principal, principal.id)


def is_owner(submission: Submission, principal: Principal) -> bool:
    """The caller answered it: by id, or on an anonymous form (no id stored)
    by the keyed stand-in only they produce."""
    user_id, customer_id = _principal_ids(principal)
    if user_id is not None and submission.user_id == user_id:
        return True
    if customer_id is not None and submission.customer_id == customer_id:
        return True
    if submission.user_id is None and submission.customer_id is None and submission.respondent_key:
        return hmac.compare_digest(submission.respondent_key, _anonymous_key(submission.form_id, principal))
    return False


def _ensure_owner(submission: Submission, principal: Principal) -> None:
    if not is_owner(submission, principal):
        raise AppError(403, "submissions.own_only")


def _ensure_can_view(submission: Submission, principal: Principal) -> None:
    if isinstance(principal, EmployeePrincipal):
        # owners always can
        if is_owner(submission, principal):
            return
        # same org + reviewer of the form
        if submission.form is not None and submission.form.organisation_id == principal.organisation_id:
            if form_access.can_review(principal, submission.form):
                return
        raise AppError(403, "submissions.view_denied")
    _ensure_owner(submission, principal)


def _ensure_in_progress(submission: Submission) -> None:
    if submission.status != "in_progress":
        raise AppError(409, "submissions.locked", status=submission.status)


def _check_and_apply_expiry(
    db: Session, submission: Submission, *, commit: bool = True
) -> bool:
    """If session is in_progress past expiry+grace, flip to expired & commit.
    Returns True if expired was applied."""
    if submission.status != "in_progress" or submission.expires_at is None:
        return False
    if _now() > submission.expires_at + GRACE:
        submission.status = "expired"
        emit_submission_event(db, "submission.expired", submission,
                              organisation_id=submission.form.organisation_id if submission.form else None)
        if commit:
            repository.save(db, submission)
        else:
            db.flush()  # before another attempt takes its place
        return True
    return False


def expire_abandoned_attempts(db: Session) -> int:
    """Background sweep: expires timed attempts the respondent walked away
    from, using the same grace period as the on-request check."""
    expired = repository.expire_open_submissions_before(db, _now() - GRACE)
    for submission, organisation_id in expired:
        emit_submission_event(db, "submission.expired", submission, organisation_id=organisation_id)
    db.commit()
    return len(expired)


def get_respondent_form(
    db: Session, *, submission_id: int, principal: Principal, returned: bool = False
) -> tuple[Form, Submission]:
    """The form behind the caller's own in-progress submission (or a
    submitted one they may still change). Tying the questions to a started
    attempt means they can't be read before the timer runs, and the
    respondent view never carries the correct answers. `returned`: a workflow
    sent the response back to be changed (E3.5), whatever the edit window."""
    submission = _load(db, submission_id, principal)
    _ensure_owner(submission, principal)
    if _check_and_apply_expiry(db, submission):
        raise AppError(409, "submissions.expired")
    if not returned and not behaviour.can_edit(submission.form, submission):
        _ensure_in_progress(submission)
    return as_answered(submission), submission


def _ensure_attempt_quota(
    db: Session, form: Form, principal: Principal, *, respondent_key: Optional[str] = None, limited: bool = True,
) -> int:
    """Return the attempt_number for the *new* attempt; raise if over quota,
    unless it isn't `limited`. One response per person (T2.2.4) caps it at 1."""
    user_id, customer_id = (None, None) if respondent_key else _principal_ids(principal)
    used = repository.count_finalized_attempts(
        db, form_id=form.id, user_id=user_id, customer_id=customer_id, respondent_key=respondent_key,
        statuses=used_statuses(form),
    )
    if limited:
        raise_if_over_quota(form, used, prefix="submissions")
    return used + 1


def response_count(db: Session, form, *, lock: bool = False) -> Optional[int]:
    """How many responses are in, for a form with a response limit (T2.11.8);
    None for one without, which costs nothing. `lock`: the caller is about to
    add a response, so the form is held until the transaction ends and two
    responses sent at once can't both take the last place."""
    if behaviour.settings_of(form).response_limit is None:
        return None
    if lock:
        forms_repository.lock_form(db, form.id)
    return repository.count_responses(db, form.id)


def ensure_consent(form, accepted: bool, *, prefix: str = "submissions") -> Optional[datetime]:
    """When the consent notice was accepted (now), None when the form has no
    notice or it wasn't ticked; a required one that wasn't is refused (T2.11.10)."""
    notice = behaviour.settings_of(form).consent
    if notice is None:
        return None
    if not accepted:
        if notice.required:
            raise AppError(422, f"{prefix}.consent_required")
        return None
    return _now()


def used_statuses(form) -> tuple[str, ...]:
    """The attempts that count against the form's limit. An exam's expired
    attempt does: its questions were seen, and letting the time run out must
    not buy another try."""
    return (*FINALIZED, "expired") if form.type == "exam" else FINALIZED


def raise_if_over_quota(form, used: int, *, prefix: str) -> None:
    limit = behaviour.max_attempts(form)
    if limit is None or used < limit:
        return
    if behaviour.settings_of(form).one_response_per_person:
        raise AppError(409, f"{prefix}.already_responded")
    raise AppError(409, f"{prefix}.max_attempts" if prefix == "public_forms" else "submissions.attempts_used",
                   max_attempts=limit)


def prefilled(form, view, token: Optional[str], *, code: str) -> Optional[behaviour.Prefill]:
    """A prefilled link's values, with its answers checked against the
    version being answered (a link made for an older version keeps only
    what still fits)."""
    prefill = behaviour.read_prefill(form, token, code=code)
    if prefill is None:
        return None
    known = _answerable_ids(view)
    file_ids = {str(f.id) for f in view.fields if f.type == "file"}
    answers = {k: v for k, v in prefill.answers.items() if k in known and k not in file_ids}
    try:
        validate_answer_values(view, answers, draft=True)
    except AppError:
        answers = {}
    prefill.answers = answers
    return prefill


def start_submission(
    db: Session, *, form_id: int, principal: Principal, prefill: Optional[str] = None,
    subject_employee_id: Optional[int] = None, subject_unit_id: Optional[int] = None, asked: bool = False,
) -> Submission:
    """The caller's attempt at a form: the one they have open, or a new one.
    `asked`: a workflow asks them to answer it (E4.1), which stands in for
    their unit and the attempts limit and for nothing else. The caller then
    commits."""
    form = forms_repository.get_form(db, form_id)
    if form is None:
        raise AppError(404, "forms.not_found")

    # another organisation's form is missing, whatever state it is in
    if isinstance(principal, EmployeePrincipal) and form.organisation_id != principal.organisation_id:
        raise AppError(404, "forms.not_found")
    _ensure_submitter_allowed(form, principal.principal)
    if not asked:
        _ensure_user_can_access_form(form, principal)
    view = published(form)
    if view is None:
        raise AppError(409, "submissions.form_unpublished")
    behaviour.ensure_taking_responses(form, prefix="submissions", responses=response_count(db, form))

    # an anonymous form stores no id, only the keyed stand-in (T2.2.8)
    key = _anonymous_key(form.id, principal) if behaviour.is_anonymous(form) else None
    user_id, customer_id = (None, None) if key else _principal_ids(principal)
    # a second tab starting the same form waits, then carries on with this attempt
    repository.lock_respondent(db, form.id, key or f"{principal.principal}:{principal.id}")

    open_sub = repository.find_open_submission(
        db, form_id=form.id, user_id=user_id, customer_id=customer_id, respondent_key=key,
    )
    if open_sub is not None:
        # if it has gone past expiry+grace, expire it and proceed to a fresh attempt
        if _check_and_apply_expiry(db, open_sub, commit=not asked):
            open_sub = None
        else:
            # an attempt started before a publish carries on with its version
            return open_sub

    attempt_number = _ensure_attempt_quota(db, form, principal, respondent_key=key, limited=not asked)
    filled = prefilled(form, view, prefill, code="submissions.prefill_invalid")
    # a signed link's subject wins over a pick (T2.5.1)
    about = subjects.from_link(db, form, filled)
    if about.empty and (subject_employee_id is not None or subject_unit_id is not None):
        about = subjects.picked(db, form, employee_id=subject_employee_id, unit_id=subject_unit_id)

    expires_at: Optional[datetime] = None
    if form.type == "exam" and form.time_limit_minutes:
        expires_at = _now() + timedelta(minutes=form.time_limit_minutes)

    return repository.create_submission(
        db,
        form_id=form.id,
        user_id=user_id,
        customer_id=customer_id,
        expires_at=expires_at,
        attempt_number=attempt_number,
        form_version_id=form.current_version_id,
        respondent_key=key,
        hidden_fields=(filled.hidden or None) if filled else None,
        answers=filled.answers if filled else None,
        # the order this attempt is shown, kept for the attempt (T2.2.9)
        question_order=_with_respondent(
            behaviour.shuffled_order(view, behaviour.new_seed()), respondent_snapshot(view, principal),
        ),
        subject_employee_id=about.employee_id,
        subject_unit_id=about.unit_id,
        subject_source=about.source,
        commit=not asked,
    )


def _with_respondent(order: Optional[dict], respondent: Optional[dict]) -> Optional[dict]:
    """The attempt's question order with the respondent's unit and role kept alongside."""
    if not respondent:
        return order
    return {**(order or {}), "respondent": respondent}


def _merged(saved: Optional[dict[str, Any]], sent: dict[str, Any]) -> dict[str, Any]:
    """A draft's answers with those just sent. An answer sent as null was
    cleared: it goes, instead of the saved one coming back."""
    return {k: v for k, v in {**(saved or {}), **sent}.items() if v is not None}


def save_draft(
    db: Session,
    *,
    submission_id: int,
    answers: dict[str, Any],
    principal: Principal,
    subject: Optional[Any] = None,
) -> Submission:
    submission = _load(db, submission_id, principal, lock=True)
    _ensure_owner(submission, principal)
    if _check_and_apply_expiry(db, submission):
        raise AppError(409, "submissions.draft_expired")
    _ensure_in_progress(submission)
    # merge answers (partial allowed); only the version's own questions are
    # kept, with values bounded by type and size
    form = as_answered(submission)
    known = _answerable_ids(form)
    incoming = {k: v for k, v in (answers or {}).items() if k in known}
    validate_answer_values(form, incoming, draft=True)
    merged = _merged(submission.answers, incoming)
    if subject is not None:
        change_subject(db, submission, employee_id=subject.employee_id, unit_id=subject.unit_id)
    merged, used = resolve_file_answers(db, form, merged, actor=principal, submission_id=submission.id)
    attach_answer_files(db, submission, used, form)
    submission.answers = merged
    return repository.save(db, submission)


def change_subject(
    db: Session, submission: Submission, *, employee_id: Optional[int], unit_id: Optional[int]
) -> None:
    """A draft's picked subject, replaced (T2.5.1). One a signed link set stays."""
    if submission.subject_source == subjects.LINK:
        raise AppError(409, "submissions.subject_locked")
    subjects.apply(submission, subjects.picked(db, submission.form, employee_id=employee_id, unit_id=unit_id))


def subject_options(
    db: Session, *, submission_id: int, principal: Principal, kind: str,
    search: Optional[str], limit: int,
) -> list[dict[str, Any]]:
    """Who or which units the respondent of this draft may pick (T2.5.1):
    active ones of the form's organisation, only what the form asks, and for
    a form meant for some units only people and units there (pick_scope)."""
    submission = _load(db, submission_id, principal)
    _ensure_owner(submission, principal)
    _ensure_in_progress(submission)
    employee_mode, unit_mode = subjects.modes(submission.form)
    if (employee_mode if kind == "employee" else unit_mode) == "off":
        raise AppError(422, "submissions.subject_not_asked")
    org = submission.form.organisation_id
    scope = subjects.pick_scope(db, submission.form)
    if kind == "employee":
        from modules.shared.lookup.employee_lookup import search_employees

        rows = search_employees(db, organisation_id=org, unit_ids=scope, search=search, limit=limit)
        return [{"id": r.id, "name": r.name, "detail": r.unit_name} for r in rows]
    from modules.shared.lookup.unit_lookup import search_units

    rows = search_units(db, allowed_ids=scope, organisation_id=org, search=search, limit=limit)
    return [{"id": r.id, "name": r.name, "detail": r.type} for r in rows]


def respondent_subject(submission: Submission):
    """What the respondent sees about the subject, or None when the form
    neither asks nor has one."""
    from .dto import RespondentSubject

    employee_mode, unit_mode = subjects.modes(submission.form)
    if (employee_mode, unit_mode) == ("off", "off") and submission.subject_source is None:
        return None
    named = subjects.names(submission)
    return RespondentSubject(
        employee=employee_mode, unit=unit_mode,
        employee_id=submission.subject_employee_id, unit_id=submission.subject_unit_id,
        employee_name=named["subject_employee_name"], unit_name=named["subject_unit_name"],
        locked=submission.subject_source == subjects.LINK,
    )


def submit_submission(
    db: Session,
    *,
    submission_id: int,
    answers: Optional[dict[str, Any]],
    principal: Principal,
    consent: bool = False,
    locale: Optional[str] = None,
) -> Submission:
    submission = _load(db, submission_id, principal, lock=True)
    _ensure_owner(submission, principal)
    if _check_and_apply_expiry(db, submission):
        raise AppError(409, "submissions.expired")
    _ensure_in_progress(submission)
    # an attempt still open when the form closed can't be handed in after it
    # the form's last place goes to whoever gets here first (T2.11.8)
    behaviour.ensure_taking_responses(
        submission.form, prefix="submissions", grace=GRACE,
        responses=response_count(db, submission.form, lock=True),
    )
    submission.consent_accepted_at = ensure_consent(submission.form, consent)

    if answers:
        submission.answers = _merged(submission.answers, answers)

    form = as_answered(submission)
    answers = submission.answers or {}
    path = path_of(form, answers, submission.hidden_fields, respondent_of(submission))
    final_answers = _prune_to_path(form, answers, path)
    submission.answers = final_answers
    validate_answer_values(form, final_answers)
    check_lookup_answers(db, form, final_answers)
    _validate_required(form, final_answers, path)
    # a branch a question picked, when nothing else says which (T2.10.10)
    subjects.apply(submission, subjects.from_answers(db, form, final_answers, subjects.of(submission)))
    subjects.ensure_complete(submission.form, submission, prefix="submissions")
    # files on skipped branches and hidden questions were pruned above, so
    # they are released here
    final_answers, used = resolve_file_answers(db, form, final_answers, actor=principal, submission_id=submission.id)
    attach_answer_files(db, submission, used, form)
    submission.answers = final_answers

    now = _now()
    is_late = bool(submission.expires_at and now > submission.expires_at)
    submission.status = "late" if is_late else "submitted"
    submission.submitted_at = now
    record_results(db, submission, form, grade_path(form, final_answers, path),
                   unit_id=submission.subject_unit_id or _unit_of(principal))
    emit_finalized_events(db, submission, form)
    # a copy of the answers to the respondent's own address, when the form sends one (T2.11.11)
    person = submission.employee if submission.user_id is not None else submission.customer
    if person is not None:
        receipt.queue(
            db, live=submission.form, answered=form, answers=final_answers, email=person.email,
            name=person.first_name, locale=locale, submission_id=submission.id,
        )
    return repository.save(db, submission)


def get_submission(
    db: Session, *, submission_id: int, principal: Principal
) -> Submission:
    submission = _load(db, submission_id, principal)
    # allowed first: someone who can't see it mustn't change it either
    _ensure_can_view(submission, principal)
    ensure_in_reviewer_units(db, submission, principal)
    _check_and_apply_expiry(db, submission)
    return submission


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
    review_in: Optional[list[str]] = None,
    only_ids: Optional[Sequence[int]] = None,
) -> tuple[list[Submission], int]:
    """`only_ids`: of these at most, by the same rules (what is behind a chart)."""
    customer_id: Optional[int] = None
    user_id: Optional[int] = None
    organisation_id: Optional[int] = None

    if isinstance(principal, EmployeePrincipal):
        can_view_all = form_access.can_review_all(principal)
        organisation_id = principal.organisation_id
        if mine_only:
            user_id = principal.id
        elif not can_view_all:
            # form creators can see all submissions for their own form
            is_form_creator = False
            if form_id is not None:
                owned = forms_repository.get_form(db, form_id)
                is_form_creator = owned is not None and owned.created_by == principal.id
            if not is_form_creator:
                user_id = principal.id
    else:
        customer_id = principal.id

    reviewing = user_id is None and customer_id is None
    if not reviewing and sort_by == "score":
        # their scores may not be revealed yet: neither is their order
        sort_by = "started_at"
    conditions: list[Any] = []
    if filters is not None and isinstance(principal, EmployeePrincipal):
        if not reviewing:
            filters = filters.model_copy(update={"min_score": None, "max_score": None})
        asked = results_service.wanted_units(db, organisation_id=principal.organisation_id, filters=filters)
        # beside a reviewer's own limit, which is added below
        units = results_service.Units(None, asked)
        conditions = results_repository.submission_conditions(
            **{**results_service.submission_args(filters, units), "statuses": None},
        )
    if only_ids is not None:
        conditions = [*conditions, Submission.id.in_(only_ids)]
    if review_in and reviewing:
        # reviews are for reviewers: a respondent's own list isn't filtered by them
        conditions = [*conditions, *repository.review_conditions(review_in, _now())]
    if reviewing and isinstance(principal, EmployeePrincipal):
        # their units' responses and their own forms' only, as their results (M5)
        conditions = [*conditions, *reviewer_conditions(principal)]

    items = repository.list_submissions(
        db,
        form_id=form_id,
        customer_id=customer_id,
        user_id=user_id,
        organisation_id=organisation_id,
        status_in=status_in,
        submitter_search=submitter_search,
        conditions=conditions,
        sort_by=sort_by,
        sort_dir=sort_dir,
        limit=limit,
        offset=offset,
    )
    total = repository.count_submissions(
        db,
        form_id=form_id,
        customer_id=customer_id,
        user_id=user_id,
        organisation_id=organisation_id,
        status_in=status_in,
        submitter_search=submitter_search,
        conditions=conditions,
    )
    return items, total


def is_anonymous_row(submission: Submission) -> bool:
    """Answered on an anonymous form: nobody's id or contact details are stored."""
    return submission.user_id is None and submission.customer_id is None and submission.contact is None \
        and bool(submission.respondent_key)


def is_anonymous_now(submission: Submission) -> bool:
    """Who sent it must not be told: answered anonymously, or its form was
    made anonymous since."""
    return is_anonymous_row(submission) or (submission.form is not None and behaviour.is_anonymous(submission.form))


def _hide_sender(read: SubmissionRead, submission: Submission, *, owner: bool) -> None:
    """Says whether it's anonymous, and then names nobody but to the sender."""
    read.anonymous = is_anonymous_now(submission)
    if read.anonymous and not owner:
        read.user_id = read.customer_id = read.submitter_name = None


def submitter_name(submission: Submission) -> Optional[str]:
    return _submitter_name(submission)


def _submitter_name(submission: Submission) -> Optional[str]:
    if submission.employee is not None:
        return submission.employee.username
    # public submissions: the name given this time, then the customer record
    contact = submission.contact or {}
    if contact.get("first_name") or contact.get("last_name"):
        return f"{contact.get('first_name', '')} {contact.get('last_name', '')}".strip()
    if submission.customer is not None:
        return f"{submission.customer.first_name} {submission.customer.last_name}"
    return None


def workflow_decisions(db: Session, submissions: Iterable[Submission]) -> dict[int, "SenderDecision"]:
    """What workflows made of these responses, by response id: one query for
    all of them (none for drafts, which no workflow has)."""
    from modules.workflow_tasks import repository as tasks_repository

    ids: dict[int, list[int]] = {}
    for s in submissions:
        if s.status in FINALIZED and s.form is not None:
            ids.setdefault(s.form.organisation_id, []).append(s.id)
    found: dict[int, "SenderDecision"] = {}
    for organisation_id, wanted in ids.items():  # one, but for a customer of several
        found.update(tasks_repository.sender_decisions(db, organisation_id, wanted))
    return found


def _decision(submission: Submission, run: Optional["SenderDecision"]) -> Optional[DecisionRead]:
    """What the sender is told came of their response. A workflow that is
    still asking, or a review in progress, is "pending" whatever was decided
    before: it may end otherwise. Else the later of the two decisions, as it
    is the one that stands. Nothing on an anonymous response."""
    if is_anonymous_now(submission):
        return None
    status = submission.review_status
    if status == "in_review" or (run is not None and run.status == "pending"):
        return DecisionRead(status="pending")
    at = submission.reviewed_at
    # nor what a reviewer wrote before senders could read it
    written = submission.review_reason if at is not None and at >= FormsEnv.SENDER_READS_REASONS_FROM else None
    if status is not None and (run is None or run.decided_at is None or (at is not None and at >= run.decided_at)):
        # a workflow that rejects gives the review no reason: the approver's comment is it
        reason = written or (run.reason if run is not None and run.status == status else None)
        return DecisionRead(status=status, reason=reason if status == "rejected" else None, decided_at=at)
    if run is None:
        return None
    return DecisionRead(
        status=run.status, reason=run.reason if run.status == "rejected" else None, decided_at=run.decided_at,
    )


def serialize_read(
    submission: Submission, *, principal: Principal, runs: Optional[dict[int, "SenderDecision"]] = None,
) -> SubmissionRead:
    """Return a SubmissionRead with score nulled out when results are not yet
    revealed. `runs`: the workflow_decisions of the responses being read."""
    form = submission.form

    owner = is_owner(submission, principal)

    is_reviewer = False
    if isinstance(principal, EmployeePrincipal) and form is not None:
        if form.organisation_id == principal.organisation_id:
            is_reviewer = form_access.can_review(principal, form)

    revealed = bool(
        is_reviewer
        or (owner and (submission.results_revealed or (form and form.results_revealed)))
    )

    read = SubmissionRead.model_validate(submission)
    read.submitter_name = _submitter_name(submission)
    read.form_name = form.name if form is not None else None
    named = subjects.names(submission)
    read.subject_employee_name = named["subject_employee_name"]
    read.subject_unit_name = named["subject_unit_name"]
    _hide_sender(read, submission, owner=owner)
    read.scored = has_score(submission)
    run = (runs or {}).get(submission.id)
    if is_reviewer:
        read.review = review_view(submission, by_workflow=run is not None and run.by_workflow_pending)
    if not revealed:
        read.score = None
    if owner and form is not None:
        read.editable_until = behaviour.editable_until(form, submission)
        read.decision = _decision(submission, run)
    return read


# ── review status (T2.10.13) ───────────────────────────────────────────────────

# where a review can go from where it is (None: not reviewed)
REVIEW_MOVES: dict[Optional[str], set[str]] = {
    None: {"in_review"},
    "in_review": {"approved", "rejected"},
    "approved": {"in_review"},
    "rejected": {"in_review"},
}


def review_view(submission: Submission, *, by_workflow: bool = False) -> ReviewRead:
    assignee = getattr(submission, "review_assignee", None)
    due = submission.review_due_at
    return ReviewRead(
        status=submission.review_status,
        assignee_id=submission.review_assignee_id,
        assignee_name=f"{assignee.first_name} {assignee.last_name}".strip() if assignee is not None else None,
        due_at=due,
        overdue=bool(submission.review_status == "in_review" and due is not None and due < _now()),
        reviewed_at=submission.reviewed_at,
        reviewed_by=submission.reviewed_by,
        reason=submission.review_reason,
        by_workflow=by_workflow,
    )


def _may_review(db: Session, submission: Submission, person, *, new: bool) -> bool:
    """`person` reviews the form and, if they are `new` to this response,
    could open it to review it: it counts under their units (M5). One who
    already has it keeps it: the panel sends them along with a new date. That
    somebody sent it themselves doesn't count: accepted for that alone, it
    would tell who sent an anonymous one."""
    from modules.auth import repository as auth_repository

    claims = auth_repository.get_role_claims(db, person.role_id) if person.role_id is not None else None
    _, is_admin, permissions = claims or (None, False, [])
    if not form_access.could_review(
        submission.form, employee_id=person.id, is_admin=is_admin, permissions=permissions,
    ):
        return False
    if not new:
        return True
    # their units as their own token would carry them
    units = units_repository.get_descendant_unit_ids(db, person.unit_id) if person.unit_id is not None else []
    return _reviews_its_unit(db, submission, EmployeePrincipal(
        id=person.id, jti="", organisation_id=person.organisation_id, is_admin=is_admin, permissions=permissions,
        unit_id=person.unit_id, assigned_unit_ids=units,  # no session: only asked about, never signed in
    ))


def _review_state(submission: Submission) -> dict[str, Any]:
    """What a review change is compared on."""
    due = submission.review_due_at
    return {
        "status": submission.review_status,
        "assignee": submission.review_assignee_id,
        "due": due.isoformat() if due else None,
    }


def apply_review_status(
    db: Session, submission: Submission, *, status: Optional[str], reason: Optional[str] = None,
    reviewed_by: Optional[int] = None, before: Optional[dict[str, Any]] = None, reason_given: bool = False,
    workflow_instance_id: Optional[int] = None,
) -> Optional[dict[str, Any]]:
    """Gives the response this review status, with the audit entry and
    submission.status_changed, in the caller's transaction (no commit). The
    caller has checked that the move is allowed. Returns what changed; None
    when nothing did.

    `before`: _review_state before the caller changed the assignee or the due
    date. `reason_given`: the reason is to be kept even if the status stays.
    `workflow_instance_id`: a workflow does it, not the person signed in."""
    before = before or _review_state(submission)
    submission.review_status = status
    if status != before["status"]:
        if status in ("approved", "rejected"):
            submission.reviewed_at = _now()
            submission.reviewed_by = reviewed_by
        submission.review_reason = reason if status in ("rejected", "in_review") else None
    elif reason_given:
        submission.review_reason = reason

    after = _review_state(submission)
    changes = {k: [before[k], after[k]] for k in before if before[k] != after[k]}
    if not changes and not reason_given:
        return None
    organisation_id = submission.form.organisation_id
    if workflow_instance_id is None:
        # the reason is the reviewer's own words about the response, kept like a grader's comment
        who, data = {}, {"reason": submission.review_reason}
    else:
        who, data = {"actor_id": None, "ip": None}, {"workflow_instance_id": workflow_instance_id}
    audit.record(
        db, "submission.review_changed", entity_type="submission", entity_id=submission.id,
        organisation_id=organisation_id, changes=changes or None, data={"form_id": submission.form_id, **data}, **who,
    )
    if "status" in changes:
        emit_submission_event(db, "submission.status_changed", submission, organisation_id=organisation_id)
    return changes


def _held_by_workflow(db: Session, submission: Submission) -> bool:
    """A workflow with an approval is under way on it. The caller holds the
    response's lock, without which no workflow starts or moves."""
    run = workflow_decisions(db, [submission]).get(submission.id)
    return run is not None and run.by_workflow_pending


def change_review(
    db: Session, *, submission_id: int, payload: ReviewUpdate, principal: Principal,
) -> Submission:
    """Moves a finished response's review on (T2.10.13): in review, then
    approved or rejected (with a reason), and back to review to reopen it;
    who reviews it and by when. The form's reviewers only, like grading, and
    never on their own response. While a workflow has it approved, its status
    is the workflow's to change. The change goes to the audit log and out as submission.status_changed,
    in the same transaction; a new assignee is told in the app. Workflows
    change the status with apply_review_status."""
    if not isinstance(principal, EmployeePrincipal):
        raise AppError(403, "submissions.review_denied")
    submission = _load(db, submission_id, principal, lock=True)
    form = submission.form
    if not form_access.can_review(principal, form):
        raise AppError(403, "submissions.review_denied")
    if is_owner(submission, principal):
        # by the caller's own token, so on an anonymous response it tells
        # nobody but its sender
        raise AppError(403, "submissions.review_own")
    ensure_in_reviewer_units(db, submission, principal)
    if submission.status not in FINALIZED:
        raise AppError(409, "submissions.not_finalized")

    sent = payload.model_fields_set
    before = _review_state(submission)
    status = submission.review_status
    if "assignee_id" in sent and payload.assignee_id is not None:
        person = employees_repository.get_employee(db, payload.assignee_id)
        if person is None or person.organisation_id != form.organisation_id or not person.is_active:
            raise AppError(422, "submissions.review_assignee_invalid")
        # someone who could open the response: they are told, with a link to it
        if not _may_review(db, submission, person, new=person.id != submission.review_assignee_id):
            raise AppError(422, "submissions.review_assignee_invalid")
        # someone to review a response nobody reviews yet puts it in review,
        # unless a workflow has it: that doesn't move the review on when it ends
        if status is None and payload.status is None and not _held_by_workflow(db, submission):
            status = "in_review"
    if payload.status is not None and payload.status != submission.review_status:
        if _held_by_workflow(db, submission):
            raise AppError(409, "submissions.review_by_workflow")
        if payload.status not in REVIEW_MOVES[submission.review_status]:
            raise AppError(
                409, "submissions.review_move", from_status=submission.review_status or "none", to=payload.status,
            )
        if payload.status == "rejected" and not payload.reason:
            raise AppError(422, "submissions.review_reason_required")
        status = payload.status

    if "assignee_id" in sent:
        submission.review_assignee_id = payload.assignee_id
    if "due_at" in sent:
        submission.review_due_at = payload.due_at
    changes = apply_review_status(
        db, submission, status=status, reason=payload.reason, reviewed_by=principal.id, before=before,
        reason_given="reason" in sent,
    )
    if changes is None:
        return submission
    new_assignee = submission.review_assignee_id
    if "assignee" in changes and new_assignee is not None and new_assignee != principal.id:
        due = submission.review_due_at
        notifications.notify(
            db, organisation_id=form.organisation_id, recipient_ids=[new_assignee],
            template="submission.review_assigned",
            params={"form": form.name, "due": due.date().isoformat() if due else "-"},
            link=f"/submissions/{submission.id}",
        )
    return repository.save(db, submission)


def has_score(submission: Submission) -> bool:
    """The score means something: an exam, or a questionnaire answered with
    scoring on (an unscored one is stored as 0)."""
    if submission.scores:
        return submission.scores.get("scored", True) is not False
    return submission.form is not None and submission.form.type == "exam"


def reveal_submission(
    db: Session, *, submission_id: int, principal: Principal
) -> Submission:
    if not isinstance(principal, EmployeePrincipal):
        raise AppError(403, "submissions.reviewers_only")
    submission = _load(db, submission_id, principal)
    form = submission.form
    if not form_access.can_review(principal, form):
        raise AppError(403, "submissions.reveal_denied")
    ensure_in_reviewer_units(db, submission, principal)
    submission.results_revealed = True
    return repository.save(db, submission)


def serialize_detail(
    submission: Submission, *, principal: Principal, runs: Optional[dict[int, "SenderDecision"]] = None,
) -> SubmissionDetail:
    """Serialize a submission for the detail endpoint, reveal-gating sensitive bits.
    `runs` as for serialize_read. Questions come from the version answered, not the form as it is now."""
    form = as_answered(submission) if submission.form is not None else None

    owner = is_owner(submission, principal)

    is_reviewer = False
    if isinstance(principal, EmployeePrincipal) and form is not None:
        if form.organisation_id == principal.organisation_id:
            is_reviewer = form_access.can_review(principal, form)

    revealed = bool(
        is_reviewer
        or (owner and (submission.results_revealed or (form and form.results_revealed)))
    )
    # an owner who may still change a response sees what they answered
    editing = owner and form is not None and behaviour.editable_until(form, submission) is not None

    # A finalized submission's answers were pruned to its path, and rules
    # read only answers on it, so the walk recovers the path. Drafts are
    # left alone: their respondent may still reach later sections.
    skipped: set[str] = set()
    if form is not None and submission.status in ("submitted", "late"):
        path = path_of(form, submission.answers or {}, submission.hidden_fields, respondent_of(submission))
        skipped = logic.not_shown_ids(form, path)

    fields: list[SubmissionDetailField] = []
    form_scored = form is not None and is_scored(form)
    if form is not None:
        # as the respondent met them: section by section
        for f in logic.ordered_fields(form):
            data = SubmissionDetailField(
                id=f.id,
                order=f.order,
                type=f.type,
                is_required=f.is_required,
                score_weight=f.score_weight,
                skipped=str(f.id) in skipped,
                grading=grade_kind(f) if form_scored else None,
            )
            if revealed:
                data.question = f.question
                data.options = f.options
                data.right_answer = f.right_answer
                if f.type == "text":
                    data.accepted_answers = read_text_scoring(f.scoring).accepted or None
                data.feedback = read_feedback(f.type, f.scoring) or None
                data.help_text = f.help_text
                data.config = respondent_config(f.type, f.config)
            fields.append(data)

    answers = submission.answers if ((owner or is_reviewer) and revealed) or editing else None

    base = SubmissionRead.model_validate(submission)
    base.submitter_name = _submitter_name(submission)
    base.form_name = form.name if form is not None else None
    named = subjects.names(submission)
    base.subject_employee_name = named["subject_employee_name"]
    base.subject_unit_name = named["subject_unit_name"]
    _hide_sender(base, submission, owner=owner)
    base.scored = has_score(submission)
    if not revealed:
        base.score = None
    if owner and form is not None:
        base.editable_until = behaviour.editable_until(form, submission)
        base.decision = _decision(submission, (runs or {}).get(submission.id))
    return SubmissionDetail(
        **base.model_dump(),
        can_review=is_reviewer,
        duration_seconds=results_service.duration_of(submission),
        # personal details: for the form's reviewers only
        contact=submission.contact if is_reviewer and not base.anonymous else None,
        hidden_fields=submission.hidden_fields if is_reviewer else None,
        answers=answers,
        scores=scores_view(submission, reviewer=is_reviewer) if revealed else None,
        # graders' points and comments, revealed with the score (T2.4.6)
        grading=grading_view(submission, reviewer=is_reviewer) if revealed else None,
        can_grade=bool(is_reviewer and not owner and form_scored and submission.status in FINALIZED
                       and not is_legacy_score(submission)),
        fields=fields,
        # what the breakdown's section scores are called
        sections=[
            SubmissionDetailSection(id=s["id"], title=s.get("title") or "")
            for s in logic.ordered_sections(form.sections or [])
        ] if revealed and form is not None else [],
    )


def delete_submission(
    db: Session, *, submission_id: int, principal: Principal
) -> None:
    submission = _load(db, submission_id, principal)
    _ensure_owner(submission, principal)
    if submission.status != "in_progress":
        raise AppError(409, "submissions.finalized_not_deletable")
    from modules.files import service as files
    from modules.workflows import table_erasure

    if submission.form is not None:
        table_erasure.erase(db, organisation_id=submission.form.organisation_id, submission_ids=[submission.id])
    files.delete_attached(db, attached_type="submission", attached_ids=[submission.id])
    repository.delete_submission(db, submission)


# --- after submitting (E2.2) ----------------------------------------------------


def ending_for(submission: Submission) -> Optional[EndingScreen]:
    """The ending screen a finished submission earned (T2.2.2), or None for
    the default thank-you."""
    if submission.status not in ("submitted", "late") or submission.form is None:
        return None
    form = as_answered(submission)
    path = path_of(form, submission.answers or {}, submission.hidden_fields, respondent_of(submission))
    return behaviour.pick_ending(form, score=submission.score, last_section_id=path.last_section_id)


def apply_edit(
    db: Session, submission: Submission, answers: dict[str, Any], *, actor, returned: bool = False,
) -> None:
    """Replaces a submitted response's answers within the form's edit window
    (T2.2.11): checked, scored and stored as a submit would, against the
    version answered. Logged and evented. No commit.

    `returned`: a workflow sent it back to be changed (E3.5), so neither the
    edit window nor a form closed since stands in the way."""
    form = as_answered(submission)
    if returned:
        if form.type != "questionnaire" or submission.status not in FINALIZED or submission.anonymised_at is not None:
            raise AppError(409, "submissions.not_editable")
    else:
        if behaviour.editable_until(form, submission) is None:
            raise AppError(409, "submissions.not_editable")
        if not behaviour.can_edit(form, submission):
            raise AppError(409, "submissions.edit_window_over")
        behaviour.ensure_taking_responses(submission.form, prefix="submissions", grace=GRACE)
        # what somebody is approving, or has approved, stays as they read it
        from modules.workflow_tasks import repository as tasks_repository

        if tasks_repository.has_approval(db, submission.id, form.organisation_id):
            raise AppError(409, "submissions.in_approval")

    path = path_of(form, answers or {}, submission.hidden_fields, respondent_of(submission))
    final_answers = _prune_to_path(form, answers or {}, path)
    validate_answer_values(form, final_answers)
    # branches and list items, as on submit: an edit link mustn't store another
    # organisation's branch or a code its list doesn't have
    check_lookup_answers(db, form, final_answers)
    _validate_required(form, final_answers, path)
    final_answers, used = resolve_keeping_stored(
        db, form, final_answers, stored=submission.answers, actor=actor, submission_id=submission.id,
    )
    attach_answer_files(db, submission, used, form)

    before = submission.score
    submission.grading = _grading_after_edit(submission.grading, submission.answers or {}, final_answers)
    kept = _kept_marks(submission, form, final_answers)
    submission.answers = final_answers
    submission.edited_at = _now()
    result = grade_path(form, final_answers, path, submission.grading, kept)
    submission.score = result.total
    submission.scores = result.as_json(form)
    results_service.replace_values(db, submission, form, result.questions, unit_id=counted_unit(db, submission))
    changed = before is None or abs(before - result.total) > 1e-9
    # the one changing an anonymous response is its respondent: who and from
    # where stay out of the log, which the form's reviewers can read
    anonymous = is_anonymous_now(submission)
    hidden = {"actor_id": None, "ip": None} if anonymous else {}
    audit.record(
        db, "submission.edited", entity_type="submission", entity_id=submission.id,
        organisation_id=form.organisation_id,
        changes={"score": [before, result.total]} if changed else None,
        data={"form_id": submission.form_id, "version_id": submission.form_version_id},
        **hidden,
    )
    emit_submission_event(db, "submission.edited", submission, organisation_id=form.organisation_id)


def edit_submission(
    db: Session, *, submission_id: int, answers: dict[str, Any], principal: Principal
) -> Submission:
    submission = _load(db, submission_id, principal, lock=True)
    _ensure_owner(submission, principal)
    apply_edit(db, submission, answers, actor=principal)
    return repository.save(db, submission)


# --- grading by hand (E2.4, T2.4.6) ---------------------------------------------


def _grading_after_edit(
    grading: Optional[dict[str, Any]], before: dict[str, Any], after: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """What graders entered still stands for the answers an edit kept. Marks
    on a changed answer go, and so does an override when anything changed:
    it was a verdict on the old answers."""
    if not grading:
        return grading
    questions = {
        k: v for k, v in (grading.get("questions") or {}).items() if before.get(k) == after.get(k)
    }
    override = grading.get("override") if before == after else None
    return _stored_grading(questions, override)


def _stored_grading(questions: dict[str, Any], override: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    data = {}
    if questions:
        data["questions"] = questions
    if override:
        data["override"] = override
    return data or None


def _entry(new: dict[str, Any], old: Optional[dict[str, Any]], by: int, at: str) -> dict[str, Any]:
    """A grader's entry, keeping who made it and when while it's unchanged."""
    if old and all(old.get(k) == v for k, v in new.items()):
        return {**new, "by": old.get("by"), "at": old.get("at")}
    return {**new, "by": by, "at": at}


def gradable(
    db: Session, submission_id: int, principal: Principal, *, lock: bool = False,
) -> tuple[Submission, Form]:
    """The submission a grader may mark, and its form as answered: another
    organisation's is a 404 (_load), then the form's reviewers only, never
    on their own response, once it's finished and scored. Grading by hand and
    AI suggestions (T2.10.25) both start here."""
    if not isinstance(principal, EmployeePrincipal):
        raise AppError(403, "submissions.grade_denied")
    submission = _load(db, submission_id, principal, lock=lock)
    if not form_access.can_review(principal, submission.form):
        raise AppError(403, "submissions.grade_denied")
    if is_owner(submission, principal):
        # a reviewer who answered it (an admin taking an exam) can't mark it
        raise AppError(403, "submissions.grade_own")
    ensure_in_reviewer_units(db, submission, principal)
    if submission.status not in FINALIZED:
        raise AppError(409, "submissions.not_finalized")
    form = as_answered(submission)
    if not is_scored(form):
        raise AppError(409, "submissions.not_scored")
    if is_legacy_score(submission):
        # kept from older rules (E1.6): grading would replace it
        raise AppError(409, "submissions.legacy_score")
    return submission, form


def grade_by_hand(
    db: Session, *, submission_id: int, payload: GradingUpdate, principal: Principal,
) -> Submission:
    """Replaces what graders entered on a finished submission (T2.4.6):
    points and a comment per question, and an override of the total with its
    reason. The submission is graded again with it straight away. Points go
    up to the question's weight; questions answered by hand count only once
    they have them."""
    submission, form = gradable(db, submission_id, principal, lock=True)

    graded = {f.id: f for f in form.fields if grade_kind(f) is not None}
    previous = submission.grading or {}
    old_questions = previous.get("questions") or {}
    at = _now().isoformat()
    questions: dict[str, Any] = {}
    for field_id, mark in payload.questions.items():
        field = graded.get(field_id)
        if field is None:
            raise AppError(422, "submissions.grade_unknown_question", id=field_id)
        if mark.points is not None and mark.points > field.score_weight + 1e-9:
            raise AppError(422, "submissions.grade_points_too_high", id=field_id, max=f"{field.score_weight:g}")
        if mark.points is None and not mark.comment:
            continue
        new = {"points": mark.points, "comment": mark.comment}
        questions[str(field_id)] = _entry(new, old_questions.get(str(field_id)), principal.id, at)
    override = None
    if payload.override is not None:
        new = {"score": payload.override.score, "reason": payload.override.reason}
        override = _entry(new, previous.get("override"), principal.id, at)

    before = submission.score
    was_final = _score_is_final(submission)
    old_override = _override_score(previous)
    submission.grading = _stored_grading(questions, override)
    answers = submission.answers or {}
    result = grade_path(
        form, answers, path_of(form, answers, submission.hidden_fields, respondent_of(submission)), submission.grading,
        _kept_marks(submission, form, answers),
    )
    submission.score = result.total
    submission.scores = result.as_json(form)
    results_service.replace_values(db, submission, form, result.questions, unit_id=counted_unit(db, submission))

    changed = [
        k for k in sorted(set(old_questions) | set(questions), key=int)
        if {a: (old_questions.get(k) or {}).get(a) for a in ("points", "comment")}
        != {a: (questions.get(k) or {}).get(a) for a in ("points", "comment")}
    ]
    record = dict(
        entity_type="submission", entity_id=submission.id, organisation_id=form.organisation_id,
    )
    if changed:
        # comments are what the respondent will read; they're not personal data
        audit.record(
            db, "submission.graded", **record,
            changes={"score": [before, result.total]} if before != result.total else None,
            data={"form_id": submission.form_id, "version_id": submission.form_version_id,
                  "questions": [int(k) for k in changed]},
        )
    new_override = override["score"] if override else None
    if new_override != old_override or (override or {}).get("reason") != (previous.get("override") or {}).get("reason"):
        audit.record(
            db, "submission.score_overridden", **record,
            changes={"override": [old_override, new_override]},
            data={"form_id": submission.form_id, "reason": override["reason"] if override else None},
        )
    if not was_final and _score_is_final(submission):
        emit_submission_event(db, "submission.graded", submission, organisation_id=form.organisation_id)
    return repository.save(db, submission)


def bulk_grade(
    db: Session, *, payload: BulkGrading, principal: Principal, locale: str = "en",
) -> BulkGradingResponse:
    """Marks several submissions at once (T2.11.16), each as grade_by_hand
    would: same checks, same audit entries, one commit per submission. Every
    id is looked up in the caller's organisation first, so one that isn't
    found refuses the whole request (404) before anything is graded. Other
    refusals (not a reviewer, not finished, points too high...) are reported
    per submission and the rest go through. The score override is left as it
    is, and so are the marks of questions not named."""
    ids = [item.submission_id for item in payload.items]
    if len(set(ids)) != len(ids):
        raise AppError(422, "submissions.bulk_duplicate")
    for submission_id in ids:
        # 404 across organisations, and across units for a unit's reviewer (M5);
        # who reviews nothing is refused per submission (gradable)
        found = _load(db, submission_id, principal)
        if isinstance(principal, EmployeePrincipal) and form_access.can_review(principal, found.form):
            ensure_in_reviewer_units(db, found, principal)

    results: list[BulkGradeResult] = []
    for item in payload.items:
        try:
            current, _ = gradable(db, item.submission_id, principal)
            kept = (current.grading or {}).get("questions") or {}
            questions = {
                int(k): QuestionGrade(points=v.get("points"), comment=v.get("comment")) for k, v in kept.items()
            }
            questions.update(item.questions)
            override = (current.grading or {}).get("override")
            update = GradingUpdate(
                questions=questions,
                override=ScoreOverride(score=override["score"], reason=override["reason"]) if override else None,
            )
            graded = grade_by_hand(db, submission_id=item.submission_id, payload=update, principal=principal)
            results.append(BulkGradeResult(submission_id=item.submission_id, ok=True, score=graded.score))
        except AppError as exc:
            db.rollback()
            results.append(BulkGradeResult(
                submission_id=item.submission_id, ok=False, error=exc.code,
                message=i18n.t(exc.code, locale, **exc.params),
            ))
    done = sum(1 for r in results if r.ok)
    return BulkGradingResponse(graded=done, failed=len(results) - done, results=results)


def scores_view(submission: Submission, *, reviewer: bool) -> Optional[dict[str, Any]]:
    """The breakdown as a submission's detail shows it. What the grader
    noticed about each written answer is for reviewers."""
    scores = submission.scores
    if reviewer or not scores or "text" not in scores:
        return scores
    return {k: v for k, v in scores.items() if k != "text"}


def grading_view(submission: Submission, *, reviewer: bool) -> Optional[dict[str, Any]]:
    """What graders entered, as a submission's detail shows it. Respondents
    see the points and comments; who graded and the override's reason stay
    with the reviewers (and the audit log)."""
    grading = submission.grading
    if not grading:
        return None
    if reviewer:
        return grading
    questions = {
        k: {"points": v.get("points"), "comment": v.get("comment")}
        for k, v in (grading.get("questions") or {}).items()
    }
    return {"questions": questions} if questions else None
