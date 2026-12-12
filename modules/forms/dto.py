import json
import re
from datetime import datetime
from typing import Annotated, Any, Literal, Optional, Union

from common.dto import CleanModel
from pydantic import (
    BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator, model_validator,
)

from modules.files.dto import LimitWrite


FieldType = Literal[
    "single_choice",
    "multi_choice",
    "boolean",
    "text",
    "date",
    "phone_number",
    "email",
    "file",
    "scale",
    # E2.1
    "long_text",
    "dropdown",
    "number",
    "nps",
    "rating",
    "likert",
    "choice_grid",
    "checkbox_grid",
    "currency",
    "slider",
    "image_choice",
    "time",
    # E2.10
    "ranking",
    "lookup",
    # display blocks: shown to respondents, never answered
    "heading",
    "paragraph",
    "image",
    "video",
]
SubmitterType = Literal["employee", "customer"]
FormType = Literal["questionnaire", "exam"]

AUTO_GRADABLE_TYPES = {"single_choice", "multi_choice", "boolean", "dropdown"}
# answers that earn points by where they sit on the question's scale (E2.4)
POINT_TYPES = {"scale", "rating", "nps", "likert"}
# graded by a person (E2.4): no answer key to compare with. A short answer
# without a reference answer is graded by hand too.
MANUAL_TYPES = {"long_text", "file"}
# every question type a weight can count for; grids and rankings count once
# they have an answer key (T2.10.5, T2.10.9)
GRADABLE_TYPES = AUTO_GRADABLE_TYPES | POINT_TYPES | MANUAL_TYPES | {"text", "choice_grid", "checkbox_grid", "ranking"}
BRANCHABLE_TYPES = {"single_choice", "boolean", "dropdown"}
# questions answered from `options`: picking one or more, or putting them in order
CHOICE_TYPES = {"single_choice", "multi_choice", "dropdown", "image_choice", "ranking"}
# rows x columns, answered with {row: column} ({row: [columns]} for checkboxes)
GRID_TYPES = {"likert", "choice_grid", "checkbox_grid"}
# content between questions: no answer, no score, never required
DISPLAY_TYPES = {"heading", "paragraph", "image", "video"}
# a display block may have no title; a question always has one
UNTITLED_TYPES = {"image", "video"}
# form_fields.options is ARRAY(String(255))
MAX_OPTION_LENGTH = 255
MAX_OPTIONS = 200
MAX_GRID_ROWS = 50
MAX_GRID_COLUMNS = 10
MAX_LONG_TEXT_LENGTH = 20000
CURRENCIES = ("SAR", "EGP", "AED", "USD")
# a ranking puts at most this many options in order (T2.10.9)
MAX_RANKING_OPTIONS = 20

# A jump target: a section id, or "end" to finish the form.
SectionTarget = Union[int, Literal["end"]]


# --- question config (T1.4.1, E2.1) --------------------------------------------
# form_fields.config holds what a question type needs beyond its options. Each
# type has one schema; a key it doesn't declare is rejected. Respondents are
# served the config, so nothing secret (answer keys, scoring) belongs in it.
# Stored without its defaults; every read fills them in (config_with_defaults).


class MediaRef(CleanModel):
    """An image uploaded for the form (files purpose `form_media`). Readers
    get its link from the form's `media` map, keyed by file id."""
    model_config = ConfigDict(extra="forbid")
    file_id: int = Field(gt=0)
    alt: Optional[str] = Field(default=None, max_length=255)


Label = Optional[Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)]]
GridLabel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_OPTION_LENGTH)]


def _distinct(values: list[str], what: str) -> list[str]:
    if len(set(values)) != len(values):
        raise ValueError(f"{what} must be distinct")
    return values


class NoConfig(CleanModel):
    """Every question type's config: an optional image shown with the
    question (T2.1.14)."""
    model_config = ConfigDict(extra="forbid")
    image: Optional[MediaRef] = None
    # the question is required only while this rule holds (T2.11.14); the
    # forms service checks it like a show/hide rule (forms/logic.py)
    required_if: Optional[Any] = None


MAX_FILES_CHOICES = (1, 5, 10)


class FileQuestionConfig(LimitWrite):
    """Limits for this question's uploads. Like an organisation's limits they
    can only tighten size and types; image settings override. (`image` here
    is the upload's image policy, so the question's picture is `image_ref`.)"""
    model_config = ConfigDict(extra="forbid")
    image_ref: Optional[MediaRef] = None
    required_if: Optional[Any] = None
    # how many files one answer may hold (T2.10.6); above 1 the answer is a list
    max_files: Literal[1, 5, 10] = 1


# --- response validation (T2.10.1) ----------------------------------------------
# Rules a typed answer must meet, as Google Forms offers them. The API is the
# judge: patterns run on RE2, which can't take exponential time on any input.

MAX_PATTERN_LENGTH = 200
MAX_VALIDATION_MESSAGE = 200
ValidationMessage = Optional[Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=MAX_VALIDATION_MESSAGE)
]]
_RE2_OPTIONS = None


def compile_pattern(pattern: str):
    """An RE2 pattern for answers; ValueError when RE2 can't compile it."""
    import re2

    global _RE2_OPTIONS
    if _RE2_OPTIONS is None:
        _RE2_OPTIONS = re2.Options()
        _RE2_OPTIONS.log_errors = False
    try:
        return re2.compile(pattern, options=_RE2_OPTIONS)
    except re2.error:
        raise ValueError("the pattern isn't a valid regular expression") from None


class _Validation(CleanModel):
    model_config = ConfigDict(extra="forbid")
    # shown to a respondent whose answer fails the rule; None: the standard text
    message: ValidationMessage = None

    @field_validator("message")
    @classmethod
    def _blank_is_none(cls, v):
        return v or None


class NumberValidation(_Validation):
    """The answer is a number (Arabic digits count) meeting `op`."""
    kind: Literal["number"]
    op: Literal["gt", "gte", "lt", "lte", "eq", "ne", "between", "not_between", "is_number", "whole"]
    value: Optional[float] = None
    # the upper end for between and not_between
    value2: Optional[float] = None

    @model_validator(mode="after")
    def _values(self):
        if self.op in ("is_number", "whole"):
            self.value = self.value2 = None
        elif self.value is None:
            raise ValueError(f"the number rule {self.op} needs a value")
        elif self.op in ("between", "not_between"):
            if self.value2 is None:
                raise ValueError(f"the number rule {self.op} needs value2")
            if self.value > self.value2:
                raise ValueError("value must not be greater than value2")
        else:
            self.value2 = None
        return self


class TextValidation(_Validation):
    kind: Literal["text"]
    op: Literal["contains", "not_contains", "email", "url"]
    # the text to look for (case and spaces at the ends aside)
    value: Optional[Annotated[str, StringConstraints(strip_whitespace=True, max_length=255)]] = None

    @model_validator(mode="after")
    def _values(self):
        if self.op in ("contains", "not_contains"):
            if not self.value:
                raise ValueError(f"the text rule {self.op} needs a value")
        else:
            self.value = None
        return self


class LengthValidation(_Validation):
    """At least (`min`) or at most (`max`) this many characters."""
    kind: Literal["length"]
    op: Literal["min", "max"]
    value: int = Field(ge=1, le=MAX_LONG_TEXT_LENGTH)


class PatternValidation(_Validation):
    kind: Literal["regex"]
    op: Literal["contains", "not_contains", "matches", "not_matches"]
    value: Annotated[str, StringConstraints(min_length=1, max_length=MAX_PATTERN_LENGTH)]

    @field_validator("value")
    @classmethod
    def _compiles(cls, v):
        compile_pattern(v)
        return v


AnswerValidation = Annotated[
    Union[NumberValidation, TextValidation, LengthValidation, PatternValidation],
    Field(discriminator="kind"),
]
LongAnswerValidation = Annotated[Union[LengthValidation, PatternValidation], Field(discriminator="kind")]


class TextConfig(NoConfig):
    validation: Optional[AnswerValidation] = None


class ChoiceConfig(NoConfig):
    # one image per option, by position; null where an option has none
    option_images: Optional[list[Optional[MediaRef]]] = Field(default=None, max_length=MAX_OPTIONS)
    # a new option order per attempt, for this question alone (T2.10.4)
    shuffle_options: bool = False


class _Selection(CleanModel):
    """How many options a several-answer question takes (T2.10.3); the same
    number for both means exactly that many."""
    min_selected: Optional[int] = Field(default=None, ge=1, le=MAX_OPTIONS)
    max_selected: Optional[int] = Field(default=None, ge=1, le=MAX_OPTIONS)

    @model_validator(mode="after")
    def _ordered(self):
        if self.min_selected and self.max_selected and self.min_selected > self.max_selected:
            raise ValueError("min_selected must not be greater than max_selected")
        return self


class SingleChoiceConfig(ChoiceConfig):
    # an "Other" choice with the respondent's own text (T2.10.2): an answer
    # that isn't one of the options is that text
    allow_other: bool = False


class MultiChoiceConfig(SingleChoiceConfig, _Selection):
    # "None of the above" (T2.11.9): one of the options, picked on its own.
    # Choosing it clears the others, and an answer with it and another
    # option is refused
    exclusive_option: Optional[str] = Field(default=None, min_length=1, max_length=MAX_OPTION_LENGTH)


class ImageChoiceConfig(ChoiceConfig, _Selection):
    # pick several pictures instead of one
    multiple: bool = False


class DropdownConfig(NoConfig):
    shuffle_options: bool = False


LookupSource = Literal["country", "city", "branch", "list"]


class LookupConfig(NoConfig):
    """A picker (T2.10.10): a country, a city (of one country, or of the
    country an earlier question picked), one of the organisation's branches,
    or an item of one of its own answer lists. The answer is the item's code;
    a branch answer may count as the branch the response is about."""
    source: LookupSource = "country"
    # "list": which of the organisation's lists (lookup_lists)
    list_id: Optional[int] = Field(default=None, gt=0)
    # "city": the cities of this country (ISO 3166 alpha-2)...
    country: Optional[Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]] = None
    # ...or of the country an earlier question picked (its key)
    country_key: Optional[Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,32}$")]] = None
    # "branch": the branch picked is the one the response is about, unless a
    # signed link already says (T2.5.1)
    sets_subject: bool = False

    @model_validator(mode="after")
    def _fits_source(self):
        if self.source == "list" and self.list_id is None:
            raise ValueError("a list picker needs list_id")
        if self.source != "list" and self.list_id is not None:
            raise ValueError("list_id is only for list pickers")
        if self.source != "city" and (self.country or self.country_key):
            raise ValueError("country and country_key are only for city pickers")
        if self.country and self.country_key:
            raise ValueError("a city picker takes country or country_key, not both")
        if self.source != "branch" and self.sets_subject:
            raise ValueError("sets_subject is only for branch pickers")
        return self


def branch_id_of(code: Any) -> Optional[int]:
    """The unit id a branch picker's answer (its code) names, or None for
    anything that isn't one: plain ASCII digits that fit a database id
    ("²" is a digit to Python, but not to int())."""
    if not isinstance(code, str) or not code.isascii() or not code.isdigit() or len(code) > 10:
        return None
    value = int(code)
    return value if 0 < value < 2**31 else None


class RankingConfig(NoConfig):
    """The options put in order (T2.10.9): all of them, or only the first
    `top_n`. The answer is the options in the order given."""
    top_n: Optional[int] = Field(default=None, ge=2, le=MAX_RANKING_OPTIONS)
    shuffle_options: bool = False


class ScaleConfig(NoConfig):
    """A linear scale from `min` to `max`; the endpoint labels stay in
    `options` ([low label, high label]). Defaults: 1 to 5, as before."""
    min: Literal[0, 1] = 1
    max: int = Field(default=5, ge=2, le=10)
    # respondents may answer "na" instead of a point
    allow_na: bool = False


class NpsConfig(NoConfig):
    """0 to 10: 9–10 promoters, 7–8 passives, 0–6 detractors."""
    low_label: Label = None
    high_label: Label = None


class RatingConfig(NoConfig):
    levels: int = Field(default=5, ge=3, le=10)
    # how a level looks (T2.10.8); the points don't change
    icon: Literal["star", "heart", "thumb"] = "star"


class LongTextConfig(NoConfig):
    max_length: Optional[int] = Field(default=None, ge=1, le=MAX_LONG_TEXT_LENGTH)
    validation: Optional[LongAnswerValidation] = None


class DateConfig(NoConfig):
    """T2.10.7: without the year an answer is --MM-DD; with the time it is
    YYYY-MM-DDTHH:MM (the respondent's own time, no zone)."""
    include_year: bool = True
    include_time: bool = False


class TimeConfig(NoConfig):
    # a time of day (HH:MM), or how long something took (HH:MM:SS)
    mode: Literal["time_of_day", "duration"] = "time_of_day"


class NumberConfig(NoConfig):
    min: Optional[float] = None
    max: Optional[float] = None
    integer_only: bool = False
    unit: Optional[Annotated[str, StringConstraints(strip_whitespace=True, max_length=16)]] = None

    @model_validator(mode="after")
    def _ordered(self):
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min must not be greater than max")
        return self


class CurrencyConfig(NoConfig):
    currency: Literal["SAR", "EGP", "AED", "USD", "OMR"] = "USD"
    # decimal places an amount may have (T2.11.1); None: the currency's own
    # (3 for OMR, 2 for the rest)
    decimals: Optional[int] = Field(default=None, ge=0, le=3)
    min: Optional[float] = Field(default=None, ge=0)
    max: Optional[float] = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _ordered(self):
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min must not be greater than max")
        return self


def currency_decimals(currency: Any, decimals: Any = None) -> int:
    """Decimal places an amount in this currency may have (T2.11.1)."""
    if isinstance(decimals, int) and not isinstance(decimals, bool) and 0 <= decimals <= 3:
        return decimals
    return 3 if currency == "OMR" else 2


MAX_SLIDER_STEPS = 1000


class SliderConfig(NoConfig):
    min: float = 0
    max: float = 100
    step: float = Field(default=1, gt=0)
    low_label: Label = None
    high_label: Label = None

    @model_validator(mode="after")
    def _fits(self):
        if self.min >= self.max:
            raise ValueError("min must be less than max")
        steps = (self.max - self.min) / self.step
        if steps > MAX_SLIDER_STEPS:
            raise ValueError(f"a slider has at most {MAX_SLIDER_STEPS} steps")
        if abs(steps - round(steps)) > 1e-9:
            raise ValueError("max - min must be a whole number of steps")
        return self


DEFAULT_LIKERT_COLUMNS = (
    "Strongly disagree", "Disagree", "Neutral", "Agree", "Strongly agree",
)


class GridConfig(NoConfig):
    """Statements (rows) answered on the same columns."""
    rows: list[GridLabel] = Field(min_length=1, max_length=MAX_GRID_ROWS)
    columns: list[GridLabel] = Field(min_length=2, max_length=MAX_GRID_COLUMNS)

    @field_validator("rows")
    @classmethod
    def _distinct_rows(cls, v):
        return _distinct(v, "rows")

    @field_validator("columns")
    @classmethod
    def _distinct_columns(cls, v):
        return _distinct(v, "columns")

    # a new row order per attempt (T2.10.4)
    shuffle_rows: bool = False


class ChoiceGridConfig(GridConfig):
    # no two rows may take the same column (T2.10.5)
    one_per_column: bool = False

    @model_validator(mode="after")
    def _enough_columns(self):
        if self.one_per_column and len(self.rows) > len(self.columns):
            raise ValueError("one response per column needs at least as many columns as rows")
        return self


class LikertConfig(GridConfig):
    """A grid whose columns are an ordered agreement scale, left to right."""
    columns: list[GridLabel] = Field(
        default_factory=lambda: list(DEFAULT_LIKERT_COLUMNS), min_length=2, max_length=MAX_GRID_COLUMNS
    )


class ParagraphConfig(CleanModel):
    """Heading and paragraph blocks: `question` is the title, `help_text` the body."""
    model_config = ConfigDict(extra="forbid")


class ImageBlockConfig(CleanModel):
    model_config = ConfigDict(extra="forbid")
    image: MediaRef


# YouTube or Vimeo; the respondent view embeds the video from its id
_VIDEO_URL = re.compile(
    r"^https://(www\.)?(youtube\.com/watch\?v=[\w-]{6,20}([&#].*)?|youtu\.be/[\w-]{6,20}(\?.*)?"
    r"|youtube\.com/(embed|shorts)/[\w-]{6,20}(\?.*)?|(player\.)?vimeo\.com/(video/)?\d{4,12}(\?.*)?)$"
)


class VideoBlockConfig(CleanModel):
    model_config = ConfigDict(extra="forbid")
    url: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]

    @field_validator("url")
    @classmethod
    def _known_host(cls, v):
        if not _VIDEO_URL.match(v):
            raise ValueError("url must be a YouTube or Vimeo link")
        return v


QUESTION_CONFIG_SCHEMAS: dict[str, type[BaseModel]] = {
    "single_choice": SingleChoiceConfig,
    "multi_choice": MultiChoiceConfig,
    "boolean": NoConfig,
    "text": TextConfig,
    "date": DateConfig,
    "phone_number": NoConfig,
    "email": NoConfig,
    "file": FileQuestionConfig,
    "scale": ScaleConfig,
    "long_text": LongTextConfig,
    "dropdown": DropdownConfig,
    "number": NumberConfig,
    "nps": NpsConfig,
    "rating": RatingConfig,
    "likert": LikertConfig,
    "choice_grid": ChoiceGridConfig,
    "checkbox_grid": ChoiceGridConfig,
    "currency": CurrencyConfig,
    "slider": SliderConfig,
    "image_choice": ImageChoiceConfig,
    "time": TimeConfig,
    "ranking": RankingConfig,
    "lookup": LookupConfig,
    "heading": ParagraphConfig,
    "paragraph": ParagraphConfig,
    "image": ImageBlockConfig,
    "video": VideoBlockConfig,
}


def split_choices(value: str, options: Optional[list[str]]) -> list[str]:
    """The choices a comma-separated text names (how several correct answers
    are stored). Options may hold commas themselves ("Yes, always"), so the
    longest run that is an option is taken first; a part that is none is
    returned as it is."""
    known = {o.strip() for o in options or []}
    parts = value.split(",")
    out: list[str] = []
    i = 0
    while i < len(parts):
        for j in range(len(parts), i, -1):
            run = ",".join(parts[i:j]).strip()
            if run and run in known:
                out.append(run)
                i = j
                break
        else:
            if parts[i].strip():
                out.append(parts[i].strip())
            i += 1
    return out


def _error_text(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(p) for p in e['loc']) or 'config'}: {e['msg']}" for e in exc.errors()
    )


def _dumped(parsed: BaseModel, **kwargs) -> dict:
    data = parsed.model_dump(exclude_none=True, **kwargs)
    if "option_images" in data:
        # keep the positions: an option without an image is a null, not a gap
        data["option_images"] = [
            img.model_dump(exclude_none=True) if img else None
            for img in getattr(parsed, "option_images") or []
        ]
    return {k: v for k, v in data.items() if v != {}}


def validate_question_config(field_type: str, config: Optional[dict]) -> Optional[dict]:
    """The config as stored: validated, defaults and unset keys dropped, None
    when empty. Types whose config has required keys (grids, image and video
    blocks) are checked even when none is sent."""
    try:
        parsed = QUESTION_CONFIG_SCHEMAS[field_type].model_validate(config or {})
    except ValidationError as exc:
        raise ValueError(f"invalid config for a {field_type} question: {_error_text(exc)}") from None
    return _dumped(parsed, exclude_defaults=True) or None


def read_config(field_type: Any, config: Any) -> Optional[BaseModel]:
    """A stored config with its defaults, or None when it doesn't fit the
    type's schema (written by hand, or by an older version)."""
    schema = QUESTION_CONFIG_SCHEMAS.get(field_type)
    if schema is None or not isinstance(config, (dict, type(None))):
        return None
    try:
        return schema.model_validate(config or {})
    except ValidationError:
        return None


def config_with_defaults(field_type: Any, config: Any) -> Optional[dict]:
    """A stored config as editors get it: every key the type declares, with
    its default where unset. One that doesn't fit is served as stored."""
    parsed = read_config(field_type, config)
    if parsed is None:
        return config if isinstance(config, dict) else None
    return _dumped(parsed) or None


def respondent_config(field_type: Any, config: Any) -> Optional[dict]:
    """A stored config as respondents get it: only the keys the type's schema
    declares, with defaults, so nothing written around the schema (by hand, or
    by an older version) is served to them."""
    schema = QUESTION_CONFIG_SCHEMAS.get(field_type)
    if schema is None or not isinstance(config, (dict, type(None))):
        return None
    parsed = read_config(field_type, config)
    if parsed is not None:
        return _dumped(parsed) or None
    return {k: v for k, v in (config or {}).items() if k in schema.model_fields} or None


def _media_id(ref: Any) -> Optional[int]:
    if isinstance(ref, dict):
        file_id = ref.get("file_id")
        if isinstance(file_id, int) and not isinstance(file_id, bool) and file_id > 0:
            return file_id
    return None


def media_ids_in_config(config: Any) -> set[int]:
    """File ids of the form images a stored config names."""
    if not isinstance(config, dict):
        return set()
    refs = [config.get("image"), config.get("image_ref"), *(config.get("option_images") or [])]
    return {i for i in map(_media_id, refs) if i is not None}


# --- form settings (T1.4.2) --------------------------------------------------


HexColor = Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]


class FormTheme(CleanModel):
    """How the respondent view looks (T2.1.15)."""
    model_config = ConfigDict(extra="forbid")
    cover: Optional[MediaRef] = None
    background_image: Optional[MediaRef] = None
    # buttons, selections and the progress bar
    primary_color: Optional[HexColor] = None
    background_color: Optional[HexColor] = None


def media_ids_in_theme(theme: Any) -> set[int]:
    if not isinstance(theme, dict):
        return set()
    refs = [theme.get("cover"), theme.get("background_image")]
    return {i for i in map(_media_id, refs) if i is not None}


# --- scoring (E2.4) -------------------------------------------------------------
# A question's weight (score_weight) is the most it can earn. What share of
# it an answer earns comes from the answer key (choices, yes/no, a short
# answer's reference), from the answer's points (POINT_TYPES), or from a
# grader (MANUAL_TYPES). The form's FormScoring says whether a questionnaire
# is scored at all, how gaps count, and how the total is graded. Both are
# frozen into each version, and never served to respondents.

MAX_GRADE_BANDS = 20
NPS_POINTS = 11


def answer_points(field_type: Any, config: Any) -> Optional[int]:
    """How many answers a points question has, low to high: a scale's points,
    a rating's levels, NPS 0-10, a Likert grid's columns."""
    parsed = read_config(field_type, config)
    if field_type == "nps":
        return NPS_POINTS
    if parsed is None:
        return None
    if field_type == "scale":
        return parsed.max - parsed.min + 1
    if field_type == "rating":
        return parsed.levels
    if field_type == "likert":
        return len(parsed.columns)
    return None


def default_points(field_type: Any, config: Any) -> Optional[list[float]]:
    """Points per answer when none are set: the answer's own value (a scale
    point, the stars given, the NPS score), or a Likert column's position
    counted from 1. The low end earns the least."""
    count = answer_points(field_type, config)
    if count is None:
        return None
    start = 0 if field_type == "nps" else 1
    if field_type == "scale":
        start = read_config(field_type, config).min
    return [float(start + i) for i in range(count)]


class QuestionScoring(CleanModel):
    """Points for a scale, rating, NPS or Likert question. An answer earns
    the question's weight times its points over the most points."""
    model_config = ConfigDict(extra="forbid")
    # points per answer from the low end up; None: the default points
    points: Optional[list[Annotated[float, Field(ge=0, le=1000)]]] = Field(
        default=None, min_length=2, max_length=MAX_GRID_COLUMNS + 1,
    )
    # the low end earns the most (a negatively worded question)
    reverse: bool = False
    # Likert statements scored the other way round, by row label
    reverse_rows: list[GridLabel] = Field(default_factory=list, max_length=MAX_GRID_ROWS)

    @field_validator("points")
    @classmethod
    def _some_points(cls, v):
        if v is not None and max(v) <= 0:
            raise ValueError("at least one answer must earn points")
        return v

    @field_validator("reverse_rows")
    @classmethod
    def _distinct_rows(cls, v):
        return _distinct(v, "reverse_rows")


MAX_ACCEPTED_ANSWERS = 50


class TextScoring(CleanModel):
    """A short answer's accepted answers, as a Google Forms quiz has them
    (T2.10.5): the answer is right when it is one of them, ignoring case,
    spaces and Arabic spelling variants. Without any, the reference answer
    (right_answer) grades it by meaning."""
    model_config = ConfigDict(extra="forbid")
    accepted: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]] = Field(
        default_factory=list, max_length=MAX_ACCEPTED_ANSWERS,
    )

    @field_validator("accepted")
    @classmethod
    def _unique(cls, v):
        return list(dict.fromkeys(v))


def read_text_scoring(scoring: Any) -> TextScoring:
    try:
        return TextScoring.model_validate(scoring or {})
    except ValidationError:
        return TextScoring()


# questions answered from a list of options: each option can carry feedback
FEEDBACK_TYPES = {"single_choice", "multi_choice", "dropdown", "image_choice"}
MAX_FEEDBACK_CHARS = 1000


class FeedbackScoring(CleanModel):
    """An explanation per option (T2.11.17), kept with the answer key
    (scoring), never in config: respondents receive config before answering.
    They read it only after submitting, when the form shows results."""
    model_config = ConfigDict(extra="forbid")
    feedback: dict[
        Annotated[str, StringConstraints(min_length=1, max_length=255)],
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_FEEDBACK_CHARS)],
    ] = Field(default_factory=dict, max_length=100)


def read_feedback(field_type: Any, scoring: Any) -> dict[str, str]:
    """The feedback per option a question's key holds; nothing when it has none."""
    if field_type not in FEEDBACK_TYPES:
        return {}
    try:
        return dict(FeedbackScoring.model_validate(scoring or {}).feedback)
    except ValidationError:
        return {}


# grids whose rows can each have a correct column (T2.10.5)
KEYED_GRID_TYPES = {"choice_grid", "checkbox_grid"}


def parse_grid_key(field_type: Any, value: Any) -> Optional[dict[str, Any]]:
    """A grid's answer key, {row: column} ({row: [columns]} for checkboxes),
    stored as JSON in right_answer. None when there's none or it doesn't parse."""
    if field_type not in KEYED_GRID_TYPES or not isinstance(value, str) or not value.strip():
        return None
    try:
        key = json.loads(value)
    except ValueError:
        return None
    return key if isinstance(key, dict) else None


def checked_grid_key(field_type: str, config: Any, value: Optional[str]) -> Optional[str]:
    """A grid answer key as stored: rows and columns of the question, rows
    without a column dropped, None when no row has one."""
    if value is None or not value.strip():
        return None
    key = parse_grid_key(field_type, value)
    if key is None:
        raise ValueError("right_answer for a grid must be a JSON object of row: column")
    parsed = read_config(field_type, config)
    rows = list(parsed.rows) if parsed is not None else []
    columns = set(parsed.columns) if parsed is not None else set()
    out: dict[str, Any] = {}
    for row, answer in key.items():
        if row not in rows:
            raise ValueError(f"right_answer names a row the grid doesn't have: {row!r}")
        if field_type == "checkbox_grid":
            picked = [answer] if isinstance(answer, str) else answer
            if not isinstance(picked, list) or not all(isinstance(c, str) and c in columns for c in picked):
                raise ValueError(f"right_answer must pick the grid's columns (row {row!r})")
            if picked:
                out[row] = list(dict.fromkeys(picked))
        else:
            if not isinstance(answer, str) or answer not in columns:
                raise ValueError(f"right_answer must pick one of the grid's columns (row {row!r})")
            out[row] = answer
    if not out:
        return None
    ordered = {row: out[row] for row in rows if row in out}
    return json.dumps(ordered, ensure_ascii=False)


def parse_ranking_key(field_type: Any, value: Any) -> Optional[list[str]]:
    """A ranking's answer key, the options in their right order, stored as
    JSON in right_answer. None when there's none or it doesn't parse."""
    if field_type != "ranking" or not isinstance(value, str) or not value.strip():
        return None
    try:
        key = json.loads(value)
    except ValueError:
        return None
    return key if isinstance(key, list) and all(isinstance(k, str) for k in key) else None


def checked_ranking_key(config: Any, options: Optional[list[str]], value: Optional[str]) -> Optional[str]:
    """A ranking key as stored: distinct options, as many as the question ranks."""
    if value is None or not value.strip():
        return None
    key = parse_ranking_key("ranking", value)
    if key is None:
        raise ValueError("right_answer for a ranking must be a JSON list of its options in order")
    options = options or []
    parsed = read_config("ranking", config)
    wanted = min(parsed.top_n, len(options)) if parsed is not None and parsed.top_n else len(options)
    if len(set(key)) != len(key) or not set(key) <= set(options) or len(key) != wanted:
        raise ValueError(f"right_answer for this ranking must put {wanted} different options in order")
    return json.dumps(key, ensure_ascii=False)


def validate_question_scoring(
    field_type: str, config: Any, scoring: Optional[dict], *, check_config: bool = True,
) -> Optional[dict]:
    """A question's scoring as stored: checked against its type and config,
    defaults dropped, None when empty."""
    if not scoring:
        return None
    if field_type == "text":
        try:
            parsed_text = TextScoring.model_validate(scoring)
        except ValidationError as exc:
            raise ValueError(f"invalid scoring: {_error_text(exc)}") from None
        return parsed_text.model_dump(exclude_defaults=True) or None
    if field_type in FEEDBACK_TYPES:
        try:
            parsed_feedback = FeedbackScoring.model_validate(scoring)
        except ValidationError as exc:
            raise ValueError(f"invalid scoring: {_error_text(exc)}") from None
        return parsed_feedback.model_dump(exclude_defaults=True) or None
    if field_type not in POINT_TYPES:
        raise ValueError(
            "scoring is only for choice questions (feedback), scale, rating, NPS and Likert questions (points) and short answers (accepted answers)"
        )
    try:
        parsed = QuestionScoring.model_validate(scoring)
    except ValidationError as exc:
        raise ValueError(f"invalid scoring: {_error_text(exc)}") from None
    if parsed.reverse_rows and field_type != "likert":
        raise ValueError("reverse_rows is only for Likert questions")
    if not check_config:
        return parsed.model_dump(exclude_defaults=True) or None
    count = answer_points(field_type, config)
    if parsed.points is not None and count is not None and len(parsed.points) != count:
        raise ValueError(f"points needs one value per answer ({count})")
    if parsed.reverse_rows:
        parsed_config = read_config(field_type, config)
        rows = set(parsed_config.rows) if parsed_config is not None else set()
        unknown = [r for r in parsed.reverse_rows if r not in rows]
        if unknown:
            raise ValueError(f"reverse_rows names rows the question doesn't have: {unknown}")
    return parsed.model_dump(exclude_defaults=True) or None


def read_question_scoring(scoring: Any) -> QuestionScoring:
    """A stored question scoring, or the defaults when it no longer fits."""
    try:
        return QuestionScoring.model_validate(scoring or {})
    except ValidationError:
        return QuestionScoring()


# how a question that earned nothing counts: as 0 points out of its weight
# ("zero"), or not at all, so it doesn't lower the score ("exclude")
GapRule = Literal["zero", "exclude"]


class GradeBand(CleanModel):
    """A grade from `min_score` (0-100) up to the next band."""
    model_config = ConfigDict(extra="forbid")
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
    min_score: float = Field(ge=0, le=100)


class SectionPassMark(CleanModel):
    model_config = ConfigDict(extra="forbid")
    section_id: int
    min_score: float = Field(ge=0, le=100)


class FormScoring(CleanModel):
    """How a form is scored (E2.4), stored in forms.scoring and frozen into
    each version. A new key needs a default here and no migration."""
    model_config = ConfigDict(extra="forbid")
    # the "scored" switch: questionnaires are scored only when it's on;
    # exams always are
    enabled: bool = False
    # pass at this total (0-100), and at each section's own mark; None: no pass/fail
    pass_mark: Optional[float] = Field(default=None, ge=0, le=100)
    section_pass_marks: list[SectionPassMark] = Field(default_factory=list, max_length=50)
    bands: list[GradeBand] = Field(default_factory=list, max_length=MAX_GRADE_BANDS)
    # a question the respondent was shown but left blank
    unanswered: GapRule = "zero"
    # a question hidden by a rule, or on a section the path skipped
    hidden: GapRule = "exclude"
    # a scale answered "not applicable"
    not_applicable: GapRule = "exclude"
    # round the scores to this many decimals; None: not rounded
    decimals: Optional[int] = Field(default=None, ge=0, le=4)

    @model_validator(mode="after")
    def _distinct(self):
        if len({b.min_score for b in self.bands}) != len(self.bands):
            raise ValueError("grade bands must start at different scores")
        if len({b.label.lower() for b in self.bands}) != len(self.bands):
            raise ValueError("grade band labels must be different")
        if len({m.section_id for m in self.section_pass_marks}) != len(self.section_pass_marks):
            raise ValueError("a section can have only one pass mark")
        self.bands = sorted(self.bands, key=lambda b: b.min_score)
        return self


def stored_scoring(scoring: Optional[FormScoring], sections: Optional[list[dict]]) -> Optional[dict]:
    """The scoring config as stored: pass marks only for sections the form
    has, defaults dropped, None when it's all defaults."""
    if scoring is None:
        return None
    ids = {s.get("id") for s in sections or []}
    marks = [m for m in scoring.section_pass_marks if m.section_id in ids]
    data = scoring.model_copy(update={"section_pass_marks": marks}).model_dump(exclude_defaults=True)
    return data or None


def read_scoring(scoring: Any) -> FormScoring:
    """A stored scoring config, or the defaults when it no longer fits."""
    try:
        return FormScoring.model_validate(scoring or {})
    except ValidationError:
        return FormScoring()


def is_scored(form_type: Any, scoring: Any) -> bool:
    return form_type == "exam" or read_scoring(scoring).enabled


MAX_ENDINGS = 20
MAX_HIDDEN_FIELDS = 20
MAX_NOTIFY_RECIPIENTS = 50
# 90 days
MAX_EDIT_WINDOW_MINUTES = 60 * 24 * 90
NotifyChannel = Literal["in_app", "email", "sms", "whatsapp", "slack"]
_REDIRECT_URL = re.compile(r"^https?://[^\s/$.?#][^\s]*$", re.IGNORECASE)
HiddenKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,39}$")]


class EndingScreen(CleanModel):
    """What a respondent sees after submitting (T2.2.2). The first ending
    whose conditions all hold is shown; one without conditions catches the rest."""
    model_config = ConfigDict(extra="forbid")
    id: int = Field(ge=1)
    title: str = Field(min_length=1, max_length=200)
    message: Optional[str] = Field(default=None, max_length=5000)
    # sent on after the ending shows
    redirect_url: Optional[str] = Field(default=None, max_length=2000)
    # sent on to another form of the same organisation (T2.11.6); checked
    # when the settings are saved and again when the ending is served
    next_form_id: Optional[int] = Field(default=None, ge=1)
    # conditions: the score (0-100) range, and the last section of the path
    # (the outcome a branch led to)
    min_score: Optional[float] = Field(default=None, ge=0, le=100)
    max_score: Optional[float] = Field(default=None, ge=0, le=100)
    section_id: Optional[int] = None

    @field_validator("redirect_url")
    @classmethod
    def _http_only(cls, v):
        if v is None or not v.strip():
            return None
        v = v.strip()
        if not _REDIRECT_URL.match(v):
            raise ValueError("redirect_url must be an http:// or https:// address")
        return v

    @model_validator(mode="after")
    def _range(self):
        if self.min_score is not None and self.max_score is not None and self.min_score > self.max_score:
            raise ValueError("an ending's min_score can't be above its max_score")
        if self.next_form_id is not None and self.redirect_url is not None:
            raise ValueError("an ending sends the respondent to a link or to a form, not both")
        return self


class NotifySettings(CleanModel):
    """Who hears about each response (T2.2.3): employees of the form's organisation."""
    model_config = ConfigDict(extra="forbid")
    employee_ids: list[int] = Field(default_factory=list, max_length=MAX_NOTIFY_RECIPIENTS)
    channels: list[NotifyChannel] = Field(default_factory=lambda: ["in_app", "email"], min_length=1)

    @field_validator("employee_ids", "channels")
    @classmethod
    def _unique(cls, v):
        return list(dict.fromkeys(v))


SubjectMode = Literal["off", "optional", "required"]


class SubjectSettings(CleanModel):
    """Whether a response records the employee and the branch (unit) it is
    about (T2.5.1). Signed prefilled links set them for anyone; with a mode
    other than "off", signed-in respondents pick them. "required": a
    response can't be handed in without one."""
    model_config = ConfigDict(extra="forbid")
    employee: SubjectMode = "off"
    unit: SubjectMode = "off"


MAX_CONSENT_LENGTH = 2000
MAX_RESPONSE_LIMIT = 1_000_000


class ConsentSettings(CleanModel):
    """A notice with a tick box before answering (T2.11.10). With `required`,
    a response can't be handed in without the tick; when it was ticked is
    kept with the response either way."""
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=MAX_CONSENT_LENGTH)
    required: bool = True

    @field_validator("text")
    @classmethod
    def _trimmed(cls, v):
        v = v.strip()
        if not v:
            raise ValueError("the notice can't be blank")
        return v


class HiddenField(CleanModel):
    """A value a prefilled link carries and the response keeps (T2.2.7),
    e.g. the branch or the employee the response is about."""
    model_config = ConfigDict(extra="forbid")
    key: HiddenKey
    label: Optional[str] = Field(default=None, max_length=120)


# one of LOCALES (common/i18n/locales.py): a language added there is added here
FormLanguage = Literal["auto", "en", "ar"]


class FormSettings(CleanModel):
    """How a form behaves, stored in forms.settings. A new setting needs a
    default here and no migration: rows without it read the default."""
    model_config = ConfigDict(extra="forbid")
    # exams only: the attempt expires this long after it starts
    time_limit_minutes: Optional[int] = Field(default=None, ge=1)
    # None: unlimited
    max_attempts: Optional[int] = Field(default=None, ge=1)
    results_revealed: bool = False
    theme: Optional[FormTheme] = None
    # --- E2.2 ---
    # responses are taken from opens_at until closes_at; closed_message is
    # shown outside that window (T2.2.1)
    opens_at: Optional[datetime] = None
    closes_at: Optional[datetime] = None
    closed_message: Optional[str] = Field(default=None, max_length=1000)
    endings: list[EndingScreen] = Field(default_factory=list, max_length=MAX_ENDINGS)
    notify: Optional[NotifySettings] = None
    # one finished response per person, whatever max_attempts says (T2.2.4)
    one_response_per_person: bool = False
    # public links: save a draft and come back with a resume link (T2.2.5)
    allow_resume: bool = False
    # public links ask for a CAPTCHA when the server has one set up (T2.2.6)
    captcha: bool = True
    hidden_fields: list[HiddenField] = Field(default_factory=list, max_length=MAX_HIDDEN_FIELDS)
    # who and where a response is about (T2.5.1); None: neither is asked
    subject: Optional[SubjectSettings] = None
    # questionnaires: who answered isn't stored (T2.2.8)
    anonymous: bool = False
    # a new order per attempt, kept for that attempt (T2.2.9)
    shuffle_questions: bool = False
    shuffle_options: bool = False
    show_progress: bool = False
    # question numbers are shown unless this is on (T2.11.2)
    hide_question_numbers: bool = False
    # how respondents go through it (T2.10.12): every question of a page at
    # once, or one question per screen
    layout: Literal["classic", "one_per_screen"] = "classic"
    # the language and direction of the public page (T2.8.1); "auto": the
    # respondent's own
    language: FormLanguage = "auto"
    # questionnaires: the respondent may change a submitted response for
    # this long after submitting it; None: never (T2.2.11)
    edit_window_minutes: Optional[int] = Field(default=None, ge=1, le=MAX_EDIT_WINDOW_MINUTES)
    # --- E2.11 ---
    # the form closes, like at closes_at, once this many responses are in (T2.11.8)
    response_limit: Optional[int] = Field(default=None, ge=1, le=MAX_RESPONSE_LIMIT)
    # a notice to tick before answering (T2.11.10)
    consent: Optional[ConsentSettings] = None
    # questionnaires: respondents who gave an email address get a copy of
    # their answers (T2.11.11)
    email_receipt: bool = False
    # which of a person's finished attempts count in results, summaries and
    # exports (T2.11.15); "all": every one
    attempt_policy: Literal["all", "best", "latest", "average"] = "all"

    @field_validator("closed_message")
    @classmethod
    def _blank_is_none(cls, v):
        return v.strip() or None if v is not None else None

    @field_validator("opens_at", "closes_at")
    @classmethod
    def _aware(cls, v):
        if v is not None and v.tzinfo is None:
            raise ValueError("opens_at and closes_at need a time zone (e.g. 2026-12-01T09:00:00Z)")
        return v

    @model_validator(mode="after")
    def _consistent(self):
        if self.opens_at and self.closes_at and self.closes_at <= self.opens_at:
            raise ValueError("closes_at must be after opens_at")
        ids = [e.id for e in self.endings]
        if len(ids) != len(set(ids)):
            raise ValueError("ending ids must be unique")
        keys = [h.key for h in self.hidden_fields]
        if len(keys) != len(set(keys)):
            raise ValueError("hidden field keys must be unique")
        return self


# Settings every row has stored since T1.4.2; the ones added later are
# stored only when they differ from their default, so rows stay small and a
# default can still change.
CORE_SETTING_KEYS = ("time_limit_minutes", "max_attempts", "results_revealed", "theme")


def stored_settings(settings: FormSettings) -> dict:
    """Settings as forms.settings stores them (JSON: dates as text)."""
    full = settings.model_dump(mode="json")
    defaults = FormSettings().model_dump(mode="json")
    return {k: v for k, v in full.items() if k in CORE_SETTING_KEYS or v != defaults.get(k)}


class FormSettingsRead(FormSettings):
    # serve what is stored, even a key this version no longer knows
    model_config = ConfigDict(extra="ignore")


class FormSettingsPatch(FormSettings):
    """FormUpdate's settings: keys sent replace the stored ones, the rest
    stay. The merged settings are checked again as a whole."""

    @model_validator(mode="after")
    def _consistent(self):
        return self


# Before `settings`, these were top-level form attributes. They're still
# accepted there and still served there, until the frontend uses `settings`.
LEGACY_SETTING_KEYS = ("time_limit_minutes", "max_attempts", "results_revealed")


def _fold_legacy_settings(data: Any) -> Any:
    """Moves top-level legacy settings into `settings`; a key sent in both
    places takes the `settings` value."""
    if not isinstance(data, dict) or not any(k in data for k in LEGACY_SETTING_KEYS):
        return data
    data = dict(data)
    settings = data.get("settings")
    if settings is not None and not isinstance(settings, dict):
        return data  # let the settings field report the bad type
    settings = dict(settings or {})
    for key in LEGACY_SETTING_KEYS:
        if key not in data:
            continue
        value = data.pop(key)
        if key == "results_revealed" and value is None:
            continue  # null used to mean "leave it as it is"
        settings.setdefault(key, value)
    data["settings"] = settings
    return data


class SectionRoute(CleanModel):
    """After a section: when `when` (a rule, see modules/forms/logic.py)
    holds, go to `to`. A section's routes are tried in order (E2.3)."""
    model_config = ConfigDict(extra="forbid")
    when: Any
    to: SectionTarget


# a field key: the server makes one for a question saved without it
FieldKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,32}$")]


class FormSectionPayload(CleanModel):
    id: int
    title: str = Field(min_length=1, max_length=255)
    description: Optional[str] = None
    order: int = 0
    score_weight: float = Field(default=1.0, gt=0)
    # where to go after this section when no route applies;
    # None means the next section by order
    next_section_id: Optional[SectionTarget] = None
    # tried in order after the section; the first that holds decides (E2.3)
    routes: Optional[list[SectionRoute]] = Field(default=None, max_length=50)


# --- question tags (T2.7.3) ------------------------------------------------------

MAX_TAGS = 10
MAX_TAG_LENGTH = 32
# letters and digits of any language, spaces, - and _
_TAG = re.compile(r"^[^\W_][\w \-]*$")
# a metric tag puts a question of one of these types in that metric
METRIC_TAG_TYPES = {
    # a scale counts only when it runs from 0 to 10
    "nps": {"nps", "scale"},
    "csat": {"scale", "rating", "boolean"},
    "ces": {"scale", "rating"},
}


def clean_tags(tags: Optional[list[str]]) -> Optional[list[str]]:
    """Tags as stored: trimmed, lower case, each once; None for none."""
    out: list[str] = []
    for tag in tags or []:
        tag = " ".join(str(tag).split()).lower()
        if not tag:
            continue
        if len(tag) > MAX_TAG_LENGTH or not _TAG.match(tag):
            raise ValueError(
                f"a tag is at most {MAX_TAG_LENGTH} letters, digits, spaces, - or _"
            )
        if tag not in out:
            out.append(tag)
    if len(out) > MAX_TAGS:
        raise ValueError(f"a question has at most {MAX_TAGS} tags")
    return out or None


def measures_metric(tag: str, field_type: Any, config: Any) -> bool:
    """A question of this type (and range) can be in the metric."""
    if field_type not in METRIC_TAG_TYPES[tag]:
        return False
    if tag == "nps" and field_type == "scale":
        parsed = read_config("scale", config)
        return parsed is not None and (parsed.min, parsed.max) == (0, 10)
    return True


class FormFieldBase(CleanModel):
    # a display block's title or text; image and video blocks may leave it empty
    question: str
    type: FieldType
    options: Optional[list[str]] = None
    right_answer: Optional[str] = None
    order: int = 0
    help_text: Optional[str] = None
    is_required: bool = False
    score_weight: float = 0.0
    section_id: Optional[int] = None
    # legacy: answer -> section to jump to; only for single_choice, dropdown
    # and boolean. Saved as its section's routes (E2.3)
    branching: Optional[dict[str, SectionTarget]] = None
    # the rule that shows the question; None: always (E2.3, forms/logic.py)
    visible_if: Optional[Any] = None
    # per-type settings; see QUESTION_CONFIG_SCHEMAS
    config: Optional[dict[str, Any]] = None
    # points per answer for scale, rating, NPS and Likert (QuestionScoring)
    scoring: Optional[dict[str, Any]] = None
    # labels for reading results; "nps", "csat" and "ces" feed that metric (T2.7.3)
    tags: Optional[list[str]] = None


class FormFieldCreate(FormFieldBase):
    # on update: existing field id to edit in place; omit for a new field.
    # An existing field sent without `config` (or `scoring`, `tags`) keeps the one it has.
    id: Optional[int] = None
    # a new question's key, so rules saved with it can name it; an existing
    # question keeps its own
    key: Optional[FieldKey] = None

    # The rules below run on writes only. FormFieldRead serves what is stored,
    # so a row that predates a rule (or was fixed by hand) can't break reads.


    @field_validator("config")
    @classmethod
    def _validate_config(cls, v, info):
        type_ = info.data.get("type")
        if type_ is None:
            # type already failed validation; that error is the useful one
            return v
        return validate_question_config(type_, v)

    @field_validator("branching")
    @classmethod
    def _validate_branching(cls, v, info):
        if not v:
            return None
        type_ = info.data.get("type")
        if type_ not in BRANCHABLE_TYPES:
            raise ValueError("branching is only allowed on single_choice, dropdown and boolean fields")
        if type_ == "boolean":
            v = {k.strip().lower(): t for k, t in v.items()}
            allowed = {"true", "false"}
        elif "options" not in info.data:
            # options already failed validation; that error is the useful one
            return v
        else:
            allowed = set(info.data.get("options") or [])
        bad = [k for k in v if k not in allowed]
        if bad:
            raise ValueError(f"branching keys must be valid answers, got: {bad}")
        return v

    @field_validator("tags")
    @classmethod
    def _validate_tags(cls, v):
        return clean_tags(v)

    @field_validator("options")
    @classmethod
    def _validate_options(cls, v, info):
        type_ = info.data.get("type")
        if type_ in CHOICE_TYPES:
            if not v or len(v) < 2:
                raise ValueError(f"{type_} fields require at least 2 options")
            if len(v) > MAX_OPTIONS:
                raise ValueError(f"a question has at most {MAX_OPTIONS} options")
        too_long = [o for o in v or [] if len(o) > MAX_OPTION_LENGTH]
        if too_long:
            raise ValueError(
                f"options must be at most {MAX_OPTION_LENGTH} characters, got one of {len(too_long[0])}"
            )
        return v

    @field_validator("right_answer")
    @classmethod
    def _validate_right_answer(cls, v, info):
        type_ = info.data.get("type")
        if v is None:
            return v
        if type_ == "text":
            # the reference answer free text is scored against (BM25 +
            # semantic similarity); blank means the question isn't graded
            return v.strip() or None
        options = info.data.get("options") or []
        if type_ in ("single_choice", "dropdown"):
            if v not in options:
                raise ValueError(f"right_answer must be one of options for {type_}")
        elif type_ == "multi_choice":
            parts = set(split_choices(v, options))
            if not parts:
                raise ValueError("right_answer must list at least one option for multi_choice")
            if not parts.issubset({o.strip() for o in options}):
                raise ValueError("right_answer values must all be in options for multi_choice")
        elif type_ == "boolean":
            if v.strip().lower() not in {"true", "false"}:
                raise ValueError("right_answer for boolean must be 'true' or 'false'")
        return v

    @model_validator(mode="after")
    def _validate_type_rules(self):
        if not self.question and self.type not in UNTITLED_TYPES:
            raise ValueError("question must not be empty")
        if self.config is None and (self.id is None or "config" in self.model_fields_set):
            # a config that is needed (grid rows, a block's picture) can't be left out
            # (an existing field sent without one keeps what it has: see _field_rows)
            self.config = validate_question_config(self.type, None)
        if self.score_weight < 0:
            raise ValueError("score_weight can't be negative")
        if self.type in DISPLAY_TYPES:
            # nothing to answer: whatever came with the block is dropped
            self.options = None
            self.right_answer = None
            self.is_required = False
            self.score_weight = 0.0
            self.branching = None
            self.scoring = None
            self.tags = None
        elif self.type in GRID_TYPES:
            self.options = None
            if self.type not in KEYED_GRID_TYPES:
                self.right_answer = None
            elif self.id is None or "config" in self.model_fields_set:
                self.right_answer = checked_grid_key(self.type, self.config, self.right_answer)
            elif self.right_answer is not None and parse_grid_key(self.type, self.right_answer) is None:
                raise ValueError("right_answer for a grid must be a JSON object of row: column")
        if self.type == "ranking" and self.options is not None:
            if len(self.options) > MAX_RANKING_OPTIONS:
                raise ValueError(f"a ranking has at most {MAX_RANKING_OPTIONS} options")
            if len(set(self.options)) != len(self.options):
                raise ValueError("a ranking's options must be distinct")
            top_n = (self.config or {}).get("top_n")
            if top_n and top_n > len(self.options):
                raise ValueError("top_n can't be more than the options there are")
            if self.id is None or "config" in self.model_fields_set:
                self.right_answer = checked_ranking_key(self.config, self.options, self.right_answer)
            elif self.right_answer is not None and parse_ranking_key(self.type, self.right_answer) is None:
                raise ValueError("right_answer for a ranking must be a JSON list of its options in order")
        if self.type in ("multi_choice", "image_choice") and self.options is not None:
            cfg = self.config or {}
            limit = max(cfg.get("min_selected") or 0, cfg.get("max_selected") or 0)
            if limit > len(self.options) + (1 if cfg.get("allow_other") else 0):
                raise ValueError("min_selected and max_selected can't be more than the options there are")
            exclusive = cfg.get("exclusive_option")
            if exclusive is not None and exclusive not in self.options:
                raise ValueError("exclusive_option must be one of the options")
        if self.scoring is not None:
            # an existing field sent without its config keeps the stored one,
            # which this payload can't check the points against
            known = self.id is None or "config" in self.model_fields_set
            self.scoring = validate_question_scoring(
                self.type, self.config, self.scoring, check_config=known,
            )
            if self.type in FEEDBACK_TYPES and self.scoring and self.options is not None:
                # an option renamed or removed in the builder leaves its note behind: dropped
                kept = {o: v for o, v in self.scoring.get("feedback", {}).items() if o in self.options}
                self.scoring = {"feedback": kept} if kept else None
        for tag in self.tags or []:
            if tag not in METRIC_TAG_TYPES:
                continue
            # (as above: a stored config this payload doesn't carry can't be checked)
            known = self.id is None or "config" in self.model_fields_set
            if self.type not in METRIC_TAG_TYPES[tag] or (
                known and not measures_metric(tag, self.type, self.config)
            ):
                raise ValueError(f"the tag {tag} doesn't fit this question's type or range")
        images = (self.config or {}).get("option_images")
        if images is not None and len(images) > len(self.options or []):
            raise ValueError("option_images can't have more entries than options")
        return self


class FormFieldRead(FormFieldBase):
    model_config = ConfigDict(from_attributes=True)
    id: int
    # stable across versions (see FormField.key); set by the server
    key: Optional[str] = None

    @field_validator("config")
    @classmethod
    def _with_defaults(cls, v, info):
        return config_with_defaults(info.data.get("type"), v)


class FormBase(CleanModel):
    name: str = Field(min_length=1, max_length=255)
    source_type: Optional[str] = None
    type: FormType = "questionnaire"
    description: Optional[str] = None
    submitter_type: list[SubmitterType] = Field(min_length=1)
    assigned_to_units: Optional[list[int]] = None

    @field_validator("submitter_type")
    @classmethod
    def _unique(cls, v):
        return list(dict.fromkeys(v))

    @field_validator("assigned_to_units")
    @classmethod
    def _unique_units(cls, v):
        if v is None:
            return v
        return list(dict.fromkeys(v))


class FormCreate(FormBase):
    settings: FormSettings = Field(default_factory=FormSettings)
    # how the form is scored (E2.4); None: the defaults (a questionnaire isn't)
    scoring: Optional[FormScoring] = None
    fields: list[FormFieldCreate] = Field(min_length=1)
    sections: Optional[list[FormSectionPayload]] = None
    # Deprecated: legacy input, folded into `settings`. Also served as copies
    # of settings, because the AI generator returns this payload to the builder.
    time_limit_minutes: Optional[int] = None
    max_attempts: Optional[int] = None
    results_revealed: bool = False

    _fold_legacy = model_validator(mode="before")(_fold_legacy_settings)

    @model_validator(mode="after")
    def _validate_constraints(self):
        if self.sections:
            section_ids = {s.id for s in self.sections}
            if any(f.section_id is None for f in self.fields):
                raise ValueError("all fields must have a section_id when sections are defined")
            bad = [f.section_id for f in self.fields if f.section_id not in section_ids]
            if bad:
                raise ValueError(f"fields reference unknown section ids: {bad}")
        else:
            if any(f.section_id is not None for f in self.fields):
                raise ValueError("section_id on fields requires sections to be defined")
        if self.type == "exam":
            # a text question counts once it has a reference answer to score
            # against; points questions count too, and so does a weighted
            # question graded by hand (E2.4)
            if not any(
                f.type in AUTO_GRADABLE_TYPES or f.type in POINT_TYPES
                or (f.type in ("text", "choice_grid", "checkbox_grid", "ranking") and f.right_answer)
                or (f.type == "text" and read_text_scoring(f.scoring).accepted)
                or (f.type in GRADABLE_TYPES and f.score_weight > 0)
                for f in self.fields
            ):
                raise ValueError("exam forms must contain at least one auto-gradable field")
            if self.settings.max_attempts is None:
                self.settings.max_attempts = 1
        for key in LEGACY_SETTING_KEYS:
            setattr(self, key, getattr(self.settings, key))
        return self


class FormUpdate(CleanModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    source_type: Optional[str] = None
    type: Optional[FormType] = None
    description: Optional[str] = None
    submitter_type: Optional[list[SubmitterType]] = None
    assigned_to_units: Optional[list[int]] = None
    # top-level time_limit_minutes, max_attempts and results_revealed are
    # still accepted and land here
    settings: Optional[FormSettingsPatch] = None
    # replaces the draft's scoring config; null resets it to the defaults
    scoring: Optional[FormScoring] = None
    is_active: Optional[bool] = None
    is_archived: Optional[bool] = None
    fields: Optional[list[FormFieldCreate]] = None
    sections: Optional[list[FormSectionPayload]] = None

    _fold_legacy = model_validator(mode="before")(_fold_legacy_settings)

    @model_validator(mode="after")
    def _validate_sections(self):
        if self.sections is not None and self.fields is not None:
            section_ids = {s.id for s in self.sections}
            if any(f.section_id is None for f in self.fields):
                raise ValueError("all fields must have a section_id when sections are defined")
            bad = [f.section_id for f in self.fields if f.section_id not in section_ids]
            if bad:
                raise ValueError(f"fields reference unknown section ids: {bad}")
        elif self.sections is None and self.fields is not None:
            if any(f.section_id is not None for f in self.fields):
                raise ValueError("section_id on fields requires sections to be defined")
        return self


class FormVersionRef(CleanModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    number: int
    published_at: datetime
    published_by: Optional[int] = None


class FormRead(FormBase):
    """The form as its editors see it: `fields` and `sections` are the draft.
    Respondents get `current_version` until the draft is published."""
    model_config = ConfigDict(from_attributes=True)
    id: int
    settings: FormSettingsRead = Field(default_factory=FormSettingsRead)
    # the draft's scoring config, with its defaults (E2.4)
    scoring: FormScoring = Field(default_factory=FormScoring)

    @field_validator("scoring", mode="before")
    @classmethod
    def _stored_scoring(cls, v):
        return v if isinstance(v, FormScoring) else read_scoring(v)

    # Deprecated copies of settings.*, until the frontend reads `settings`
    time_limit_minutes: Optional[int] = None
    max_attempts: Optional[int] = None
    results_revealed: bool = False
    is_active: bool
    is_archived: bool
    public_token: Optional[str] = None
    created_at: datetime
    created_by: Optional[int]
    fields: list[FormFieldRead] = []
    sections: Optional[list[dict]] = None
    # a response has been submitted (drafts don't count). Filled in by the
    # controller. Edits no longer lock: they go into the next version.
    has_submissions: bool = False
    current_version: Optional[FormVersionRef] = None
    # the draft differs from current_version (or nothing is published yet);
    # filled in by the controller
    has_unpublished_changes: bool = False
    # links to the images the draft and the theme use, by file id (E2.1);
    # filled in by the controller. Links expire: reload the form for new ones.
    media: dict[str, str] = {}
    # a fingerprint of the draft (T2.10.11): send it back as If-Match on a
    # save, so a save over a newer draft (another tab) is refused
    draft_etag: Optional[str] = None


class FormSummary(CleanModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    type: str
    is_active: bool
    is_archived: bool
    submitter_type: list[str]
    assigned_to_units: Optional[list[int]] = None
    time_limit_minutes: Optional[int] = None
    max_attempts: Optional[int] = None
    results_revealed: bool = False
    created_at: datetime
    created_by: Optional[int]
    current_version_id: Optional[int] = None
    # a public link exists (an ending can send respondents to the form, T2.11.6)
    has_public_link: bool = False


MyStatus = Literal["not_started", "in_progress", "submitted", "late", "expired"]


class AssignedFormSummary(FormSummary):
    my_status: MyStatus = "not_started"
    attempts_used: int = 0
    # whether it takes responses now, by its dates
    availability: Literal["open", "not_yet_open", "closed"] = "open"
    opens_at: Optional[datetime] = None
    closes_at: Optional[datetime] = None
    # the caller may start (or carry on with) an attempt now
    can_start: bool = True


# --- versions (E1.5) ---------------------------------------------------------


class FormVersionSummary(FormVersionRef):
    question_count: int = 0
    # finalized responses to this version
    submission_count: int = 0


class FormVersionRead(FormVersionRef):
    type: str
    sections: Optional[list[dict]] = None
    scoring: FormScoring = Field(default_factory=FormScoring)
    fields: list[FormFieldRead] = []
    media: dict[str, str] = {}

    @field_validator("scoring", mode="before")
    @classmethod
    def _stored_scoring(cls, v):
        return v if isinstance(v, FormScoring) else read_scoring(v)


class DiffItem(CleanModel):
    # questions: their key; sections: their id
    ref: Union[str, int]
    label: str
    # attribute names that differ; values are in the two versions
    changes: list[str] = []


class DiffPart(CleanModel):
    added: list[DiffItem] = []
    removed: list[DiffItem] = []
    changed: list[DiffItem] = []


class FormRegradeRead(CleanModel):
    """A regrade started (T2.4.7): the answer key of `version` was given to
    the older versions in `versions_fixed` (those that differed), with the
    keys of the questions it changed. The responses are regraded in the
    worker."""
    version: int
    versions_fixed: list[int] = []
    questions: list[str] = []


class FormVersionDiff(CleanModel):
    # None: the empty form before version 1
    from_number: Optional[int]
    # a version number, or "draft"
    to: Union[int, Literal["draft"]]
    questions: DiffPart
    sections: DiffPart
    # the form's scoring config (E2.4) differs
    scoring_changed: bool = False

    @property
    def is_empty(self) -> bool:
        return not self.scoring_changed and not any(
            getattr(part, kind) for part in (self.questions, self.sections)
            for kind in ("added", "removed", "changed")
        )


class LookupOption(CleanModel):
    """An answer a picker offers (T2.10.10): what is stored, and what is shown."""
    code: str
    label: str


class PrefillLinkCreate(CleanModel):
    """A signed link (T2.2.7): `hidden` values are kept with the response and
    can't be changed; `answers` (by question id) are where the respondent starts.
    `subject_*` say who and which branch the responses are about (T2.5.1),
    e.g. a QR code at a branch desk; the respondent can't change them."""
    model_config = ConfigDict(extra="forbid")
    hidden: dict[str, Annotated[str, StringConstraints(max_length=500)]] = Field(default_factory=dict)
    answers: dict[str, Any] = Field(default_factory=dict)
    subject_employee_id: Optional[int] = None
    subject_unit_id: Optional[int] = None
    expires_in_days: Optional[int] = Field(default=None, ge=1, le=365)


class PrefillLinkRead(CleanModel):
    # add as ?prefill=<token> to the form's link
    token: str
    expires_at: Optional[datetime] = None


# --- dry run (T2.10.26) ---------------------------------------------------------


class DryRunRespondent(CleanModel):
    model_config = ConfigDict(extra="forbid")
    unit: Optional[int] = Field(default=None, ge=1, strict=True)
    role: Optional[int] = Field(default=None, ge=1, strict=True)


class DryRunRequest(CleanModel):
    """Answers to try a form's logic with. Nothing is saved."""
    model_config = ConfigDict(extra="forbid")
    # by question id or by question key
    answers: dict[str, Any] = Field(default_factory=dict, max_length=500)
    # the values a prefilled link would carry, for rules that read them
    hidden: dict[str, Any] = Field(default_factory=dict, max_length=50)
    # "published": as respondents get it now; "draft": the builder's unsaved-to-respondents copy
    version: Literal["published", "draft"] = "published"
    # the unit and role to test as, for rules that read them (T2.11.13). Only
    # a dry run takes these from the request: it is the builder trying the
    # form, and real responses take them from the respondent's token
    respondent: DryRunRespondent = Field(default_factory=DryRunRespondent)


class DryRunQuestion(CleanModel):
    field_id: int
    key: Optional[str] = None
    question: str
    type: str
    section_id: Optional[int] = None


class DryRunProblem(CleanModel):
    """What a real submit would refuse."""
    field_id: Optional[int] = None
    key: Optional[str] = None
    code: str
    detail: str


class LogicWarning(CleanModel):
    """Something in the form's logic that is probably a mistake (T2.11.12)."""
    # unreached_section, route_never_holds, route_shadowed, question_never_shown,
    # rule_reads_missing, section_empty
    code: str
    section_id: Optional[int] = None
    field_id: Optional[int] = None
    # the question a rule reads, for rule_reads_missing
    key: Optional[str] = None


class LogicCheckRead(CleanModel):
    warnings: list[LogicWarning] = []


class DryRunRead(CleanModel):
    # the published version number tried, None for the draft
    version: Optional[int] = None
    # sections visited, in order; None when the form has no sections
    sections: Optional[list[int]] = None
    # questions shown on that path, in order (display blocks left out)
    shown: list[DryRunQuestion] = []
    # keys of the questions the path doesn't show
    skipped: list[str] = []
    # the answers a submit would keep (those on the path, tidied), by question id
    answers: dict[str, Any] = {}
    # answer keys sent that name no question
    unknown: list[str] = []
    problems: list[DryRunProblem] = []
    # the score, as a submission's: None for a questionnaire with scoring off
    score: Optional[dict[str, Any]] = None
    ending: Optional[dict[str, Any]] = None
