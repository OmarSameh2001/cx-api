"""Shape and size checks for answer values, per question type.

Answers arrive as free JSON keyed by field id. Unknown keys are dropped before
this runs (see `_prune_to_path`); this rejects values that a question could
never produce, and bounds their size so a submission can't grow without limit.
Empty values pass here: whether one is allowed is `_validate_required`'s call.
"""

import math
import re
import unicodedata
from datetime import date
from typing import Any, Optional

from pydantic import EmailStr, TypeAdapter, ValidationError

from common.dto import _walk
from common.errors import AppError
from common.i18n import Phrase
from modules.forms.dto import (
    DISPLAY_TYPES,
    GRID_TYPES,
    MAX_LONG_TEXT_LENGTH,
    compile_pattern,
    currency_decimals,
    read_config,
    split_choices,
)
from modules.forms.model import Form, FormField

MAX_TEXT_LENGTH = 5000
# no number answer (a quantity, an amount, a point) is beyond this, either way:
# bigger ones overflow averages and sums, and mean nothing
MAX_NUMBER = 1e15
MAX_SHORT_LENGTH = 255
# the respondent's own text for "Other" (T2.10.2)
MAX_OTHER_LENGTH = 500
# a scale answer that isn't a point (when the scale allows it)
NOT_APPLICABLE = "na"
_TIME = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
# T2.10.7: hours, minutes, seconds
DURATION_PATTERN = re.compile(r"^[0-9]{1,3}:[0-5][0-9]:[0-5][0-9]$")
_DATE_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2})T(([01][0-9]|2[0-3]):[0-5][0-9])$")
_DAY_MONTH = re.compile(r"^--(\d{2})-(\d{2})$")
_DAY_MONTH_TIME = re.compile(r"^--(\d{2})-(\d{2})T(([01][0-9]|2[0-3]):[0-5][0-9])$")
_URL = re.compile(r"^(https?://)?([\w-]+\.)+[\w-]{2,}(:[0-9]{1,5})?([/?#]\S*)?$", re.IGNORECASE)
# a custom message from the question's validation, said as it was written
CUSTOM = "submissions.problem_custom"

_FILE_ANSWER_KEYS = {"file_id", "token", "name", "content_type", "size"}
_EMAIL = TypeAdapter(EmailStr)
_DIRECTION_MARKS = re.compile("[\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_PHONE = re.compile(r"^\+?[0-9 ()\-.]{3,32}$")


def plain_digits(text: str) -> str:
    """Arabic-Indic (and other) digits as 0-9, and without the direction
    marks phones paste with a number (T2.8.1)."""
    text = _DIRECTION_MARKS.sub("", text)
    return "".join(str(unicodedata.decimal(c)) if c.isdecimal() and not c.isascii() else c for c in text)


def tidy_answer(field: Any, value: Any) -> Any:
    """An answer as it is stored: phone numbers, dates and times in 0-9
    whatever the keyboard."""
    if field.type in ("phone_number", "date", "time") and isinstance(value, str):
        return plain_digits(value)
    return value


# characters that show nothing: spaces, zero-width and direction marks
_BLANK = re.compile(r"[\s\u200b-\u200f\u2060\u2066-\u2069\u202a-\u202e\ufeff\u00ad]*")


def _is_empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _raw_number(value: Any) -> Optional[float]:
    """A number answer as a float (maybe infinite or NaN): a JSON number, or
    the text of one. An integer too big for a float is infinite."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        try:
            return float(value)
        except OverflowError:
            return math.inf if value > 0 else -math.inf
    if isinstance(value, float):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return float(value.strip())
        except (ValueError, OverflowError):
            return None
    return None


def as_number(value: Any) -> Optional[float]:
    """A number answer as a float: a JSON number, or the text of one. None
    when it isn't one, or is NaN, infinite or beyond MAX_NUMBER."""
    number = _raw_number(value)
    if number is None or not math.isfinite(number) or abs(number) > MAX_NUMBER:
        return None
    return number


def _number_problem(value: Any) -> Optional[Phrase]:
    """Why `value` is not a usable number, or None."""
    if as_number(value) is not None:
        return None
    number = _raw_number(value)
    if number is not None and not math.isnan(number):
        return _says("number_range", max=f"{MAX_NUMBER:.0f}")
    return _says("number")


def _whole(value: Any) -> Optional[int]:
    number = as_number(value)
    if number is None or number != int(number):
        return None
    return int(number)


def is_incomplete(field: Any, value: Any) -> bool:
    """A required question without an answer: nothing, or only spaces and
    other invisible characters. A grid needs every row."""
    if _is_empty(value) or (isinstance(value, str) and _BLANK.fullmatch(value)):
        return True
    if field.type in GRID_TYPES:
        config = read_config(field.type, field.config)
        if config is None or not isinstance(value, dict):
            return True
        return any(_is_empty(value.get(row)) for row in config.rows)
    return False


def _says(name: str, **params: Any) -> Phrase:
    """A problem, as the end of "Answer to ... " (submissions.problem_<name>)."""
    return Phrase(f"submissions.problem_{name}", params)


def _range_problem(number: float, low: Optional[float], high: Optional[float]) -> Optional[Phrase]:
    if low is not None and number < low:
        return _says("min", min=f"{low:g}")
    if high is not None and number > high:
        return _says("max", max=f"{high:g}")
    return None


def _other_problem(text: str) -> Optional[Phrase]:
    if not text.strip():
        return _says("option")
    return _says("other_length", max=MAX_OTHER_LENGTH) if len(text) > MAX_OTHER_LENGTH else None


def _choice_problem(
    value: Any, options: list[str], *, multiple: bool, config: Any = None, draft: bool = False,
) -> Optional[Phrase]:
    allow_other = bool(getattr(config, "allow_other", False))
    if not multiple:
        if not isinstance(value, str):
            return _says("option")
        if value in options:
            return None
        return _other_problem(value) if allow_other else _says("option")
    parts = split_choices(value, options) if isinstance(value, str) else value
    if not isinstance(parts, list) or not all(isinstance(p, str) for p in parts):
        return _says("options_list")
    parts = [p.strip() for p in parts if p.strip()]
    known = {o.strip() for o in options}
    others = [p for p in parts if p not in known]
    if len(parts) != len(set(parts)) or (others and not allow_other) or len(others) > 1:
        return _says("options_distinct")
    if others and (problem := _other_problem(others[0])):
        return problem
    # "None of the above" is picked on its own (T2.11.9), drafts included
    exclusive = getattr(config, "exclusive_option", None)
    if exclusive and exclusive.strip() in parts and len(parts) > 1:
        return _says("options_exclusive", option=exclusive)
    if draft or config is None:
        return None
    low, high = getattr(config, "min_selected", None), getattr(config, "max_selected", None)
    if low and high and low == high and len(parts) != low:
        return _says("select_exact", count=low)
    if low and len(parts) < low:
        return _says("select_min", min=low)
    if high and len(parts) > high:
        return _says("select_max", max=high)
    return None


def _grid_problem(field: Any, value: Any) -> Optional[Phrase]:
    config = read_config(field.type, field.config)
    if config is None:
        return _says("no_grid")
    if not isinstance(value, dict) or set(value) - set(config.rows):
        return _says("grid_rows")
    for answer in value.values():
        if _is_empty(answer):
            continue
        if field.type == "checkbox_grid":
            ok = (
                isinstance(answer, list)
                and all(isinstance(a, str) and a in config.columns for a in answer)
                and len(answer) == len(set(answer))
            )
        else:
            ok = isinstance(answer, str) and answer in config.columns
        if not ok:
            return _says("grid_columns")
    if getattr(config, "one_per_column", False):
        used = [c for a in value.values() if not _is_empty(a) for c in ([a] if isinstance(a, str) else a)]
        if len(used) != len(set(used)):
            return _says("one_per_column")
    return None


def point_range(field: Any) -> tuple[int, int]:
    """The lowest and highest point of a scale, NPS or rating question."""
    if field.type == "nps":
        return 0, 10
    config = read_config(field.type, field.config)
    if field.type == "rating":
        return 1, config.levels if config else 5
    return (config.min, config.max) if config else (1, 5)


def _lookup_problem(field: Any, value: Any) -> Optional[Phrase]:
    """A picker's answer is a code (T2.10.10). Countries and cities are
    checked here; branches and answer lists need the database
    (submissions.service.check_lookup_answers)."""
    from common.services import places

    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        return _says("option")
    config = read_config(field.type, field.config)
    source = config.source if config is not None else "country"
    if source == "country" and not places.is_country(value):
        return _says("option")
    if source == "city" and not places.is_city(value, config.country if config else None):
        return _says("option")
    return None


def _ranking_problem(field: Any, value: Any, options: list[str], *, draft: bool) -> Optional[Phrase]:
    """A ranking (T2.10.9): its options in order, each once; on submit all of
    them, or the first top_n."""
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return _says("ranking")
    if len(value) != len(set(value)) or not set(value) <= set(options):
        return _says("ranking")
    config = read_config(field.type, field.config)
    top_n = min(config.top_n, len(options)) if config is not None and config.top_n else None
    if len(value) > (top_n or len(options)):
        return _says("ranking")
    if draft or not value:
        return None
    if top_n and len(value) < top_n:
        return _says("rank_top", count=top_n)
    if not top_n and len(value) < len(options):
        return _says("rank_all")
    return None


def _typed_number(text: str) -> Optional[float]:
    """A typed number in any digits; the Arabic decimal mark counts as a point."""
    return as_number(plain_digits(text).replace("\u066b", ".").strip())


def _fails(rule: Any, problem: Phrase) -> Phrase:
    """The rule's own message when it has one, else the standard problem."""
    message = getattr(rule, "message", None)
    return Phrase(CUSTOM, {"message": message}) if message else problem


def _g(number: Optional[float]) -> str:
    return "" if number is None else f"{number:g}"


def _validation_problem(rule: Any, value: str) -> Optional[Phrase]:
    """Why a typed answer fails its question's response validation (T2.10.1)."""
    kind, op = rule.kind, rule.op
    if kind == "number":
        number = _typed_number(value)
        if number is None:
            return _fails(rule, _says("number"))
        a, b = rule.value, rule.value2
        if op in ("between", "not_between"):
            inside = a is not None and b is not None and a <= number <= b
            ok = inside if op == "between" else not inside
            return None if ok else _fails(rule, _says(op, min=_g(a), max=_g(b)))
        checks = {
            "is_number": (True, _says("number")),
            "whole": (number == int(number), _says("whole")),
            "gt": (a is not None and number > a, _says("gt", value=_g(a))),
            "gte": (a is not None and number >= a, _says("min", min=_g(a))),
            "lt": (a is not None and number < a, _says("lt", value=_g(a))),
            "lte": (a is not None and number <= a, _says("max", max=_g(a))),
            "eq": (a is not None and number == a, _says("eq", value=_g(a))),
            "ne": (a is not None and number != a, _says("ne", value=_g(a))),
        }
        ok, problem = checks[op]
        return None if ok else _fails(rule, problem)
    if kind == "text":
        if op in ("contains", "not_contains"):
            found = (rule.value or "").casefold() in value.casefold()
            if found == (op == "contains"):
                return None
            return _fails(rule, _says(op, text=rule.value or ""))
        if op == "email":
            try:
                _EMAIL.validate_python(value.strip())
                return None
            except ValidationError:
                return _fails(rule, _says("email"))
        return None if _URL.match(value.strip()) else _fails(rule, _says("url"))
    if kind == "length":
        length = len(value)
        if op == "min" and length < rule.value:
            return _fails(rule, _says("min_length", min=rule.value))
        if op == "max" and length > rule.value:
            return _fails(rule, _says("length", max=rule.value))
        return None
    if kind == "regex":
        try:
            pattern = compile_pattern(rule.value)
        except ValueError:
            return None  # stored before RE2 checked it: nothing to hold against the answer
        if op in ("matches", "not_matches"):
            hit = pattern.fullmatch(value) is not None
            ok = hit if op == "matches" else not hit
        else:
            hit = pattern.search(value) is not None
            ok = hit if op == "contains" else not hit
        return None if ok else _fails(rule, _says("pattern"))
    return None


def _date_problem(config: Any, value: str) -> Optional[Phrase]:
    """A date answer in the form its question asks for (T2.10.7)."""
    include_year = getattr(config, "include_year", True)
    include_time = getattr(config, "include_time", False)
    if include_year:
        wanted = "date_time" if include_time else "date"
        m = _DATE_TIME.match(value) if include_time else None
        day = m.group(1) if m else value
        if (include_time and not m) or len(day) != 10:
            return _says(wanted)
        try:
            date.fromisoformat(day)
        except ValueError:
            return _says(wanted)
        return None
    wanted = "day_month_time" if include_time else "day_month"
    m = (_DAY_MONTH_TIME if include_time else _DAY_MONTH).match(value)
    if not m:
        return _says(wanted)
    try:
        # 2000 is a leap year, so 29 February is a day of the year too
        date(2000, int(m.group(1)), int(m.group(2)))
    except ValueError:
        return _says(wanted)
    return None


def _file_problem(value: Any) -> Optional[Phrase]:
    # {"file_id": 12} from the upload, plus "token" for public respondents;
    # stored answers also carry name, content_type and size
    if not isinstance(value, dict) or set(value) - _FILE_ANSWER_KEYS:
        return _says("file")
    file_id = value.get("file_id")
    if not isinstance(file_id, int) or isinstance(file_id, bool) or file_id <= 0:
        return _says("file")
    token = value.get("token")
    if token is not None and (not isinstance(token, str) or len(token) > 128):
        return _says("file_token")
    return None


def file_items(value: Any) -> list[Any]:
    """A file answer's files: one {file_id, ...}, or a list of them (T2.10.6)."""
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return list(value)
    return []


def _problem(field: FormField, value: Any, *, draft: bool) -> Optional[Phrase]:
    """Why `value` can't be an answer to `field`, or None if it can. A draft
    is saved mid-typing: formats and ranges wait for the submit."""
    options = field.options or []
    type_ = field.type
    if type_ in DISPLAY_TYPES:
        return _says("display")
    if type_ == "dropdown":
        return _choice_problem(value, options, multiple=False)
    if type_ == "ranking":
        return _ranking_problem(field, value, options, draft=draft)
    if type_ == "lookup":
        return _lookup_problem(field, value)
    if type_ in ("single_choice", "multi_choice", "image_choice"):
        config = read_config(type_, field.config)
        multiple = type_ == "multi_choice" or bool(type_ == "image_choice" and config and config.multiple)
        return _choice_problem(value, options, multiple=multiple, config=config, draft=draft)
    if type_ in GRID_TYPES:
        return _grid_problem(field, value)
    if type_ == "boolean":
        ok = isinstance(value, bool) or (
            isinstance(value, str) and value.strip().lower() in ("true", "false")
        )
        return None if ok else _says("boolean")
    if type_ == "file":
        config = read_config(type_, field.config)
        most = config.max_files if config is not None else 1
        if not isinstance(value, (dict, list)):
            return _says("file")
        if isinstance(value, list):
            if most == 1:
                return _says("file")
            if len(value) > most:
                return _says("files_count", max=most)
            ids = [v.get("file_id") for v in value if isinstance(v, dict)]
            if len(ids) != len(set(ids)):
                return _says("file")
        for item in file_items(value):
            if problem := _file_problem(item):
                return problem
        return None
    if type_ in ("scale", "nps", "rating"):
        low, high = point_range(field)
        if type_ == "scale" and value == NOT_APPLICABLE:
            config = read_config(type_, field.config)
            if config is not None and config.allow_na:
                return None
        point = _whole(value)
        ok = point is not None and low <= point <= high
        return None if ok else _says("point", min=low, max=high)
    if type_ in ("number", "currency", "slider"):
        if problem := _number_problem(value):
            return problem
        number = as_number(value)
        config = read_config(type_, field.config)
        if config is None or draft:
            return None
        if type_ == "currency":
            places = currency_decimals(config.currency, config.decimals)
            if abs(number * 10**places - round(number * 10**places)) > 1e-6:
                return _says("decimals", max=places)
        if type_ == "number" and config.integer_only and number != int(number):
            return _says("whole")
        if type_ == "slider":
            steps = (number - config.min) / config.step
            if abs(steps - round(steps)) > 1e-6:
                return _says("step", step=f"{config.step:g}", min=f"{config.min:g}")
        low = config.min
        if type_ == "currency" and low is None:
            low = 0  # amounts are never negative
        return _range_problem(number, low, config.max)
    if not isinstance(value, str):
        return _says("text")
    if type_ in ("text", "long_text"):
        config = read_config(type_, field.config)
        if type_ == "text":
            limit = MAX_TEXT_LENGTH
        else:
            limit = (config.max_length if config else None) or MAX_LONG_TEXT_LENGTH
        if len(value) > limit:
            return _says("length", max=limit)
        rule = getattr(config, "validation", None) if config is not None else None
        return None if draft or rule is None else _validation_problem(rule, value)
    if len(value) > MAX_SHORT_LENGTH:
        return _says("length", max=MAX_SHORT_LENGTH)
    if draft:
        return None
    if type_ == "date":
        return _date_problem(read_config(type_, field.config), value)
    elif type_ == "email":
        try:
            _EMAIL.validate_python(value)
        except ValidationError:
            return _says("email")
    elif type_ == "phone_number":
        if not _PHONE.match(value):
            return _says("phone")
    elif type_ == "time":
        config = read_config(type_, field.config)
        if config is not None and config.mode == "duration":
            if not DURATION_PATTERN.match(value):
                return _says("duration")
        elif not _TIME.match(value):
            return _says("time")
    return None


def validate_answer_values(
    form: Form, answers: dict[str, Any], *, draft: bool = False
) -> None:
    by_id = {str(f.id): f for f in form.fields}
    for key, value in answers.items():
        field = by_id.get(key)
        if field is None or _is_empty(value):
            continue
        try:
            _walk(value)
        except ValueError:  # NUL or a lone surrogate: the database can't hold it
            raise AppError(422, "validation.bad_text") from None
        problem = _problem(field, value, draft=draft)
        if problem and problem.code == CUSTOM:
            raise AppError(
                422, "submissions.answer_custom", question=field.question, message=problem.params.get("message"),
            )
        if problem:
            raise AppError(422, "submissions.answer_invalid", question=field.question, problem=problem)
