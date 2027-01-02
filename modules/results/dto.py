from datetime import datetime, timezone
from typing import Annotated, Any, Literal, Optional

from common.dto import CleanModel
from pydantic import ConfigDict, Field, StringConstraints, field_validator, model_validator

GroupBy = Literal[
    "question_key", "question_type", "section_id", "form_id", "form_version_id",
    "unit_id", "subject_employee_id",
    # the answer itself: an option, yes/no, a scale point (one row per option
    # picked in a multiple-choice answer)
    "value",
    # submitted time, truncated in UTC; the row's key is "period"
    "day", "week", "month",
]
Measure = Literal[
    # answers (options, when grouped by value), and distinct submissions
    "count", "submissions",
    # over number answers (scales)
    "avg_number", "min_number", "max_number", "sum_number",
    # over graded questions: average points, and points earned as a % of possible
    "avg_score", "score_percent",
]
_TIME_BUCKETS = {"day", "week", "month"}


SubmissionStatusName = Literal["in_progress", "submitted", "late", "expired"]


class ResultsFilters(CleanModel):
    form_version_ids: Optional[list[int]] = Field(default=None, max_length=100)
    question_keys: Optional[list[str]] = Field(default=None, max_length=200)
    # within the units the caller may see; answers without a unit (public
    # links) are left out whenever units are given
    unit_ids: Optional[list[int]] = Field(default=None, max_length=500)
    # with the units under them too (a region with its branches)
    include_sub_units: bool = False
    # narrows the units further: both must match (T2.7.4)
    branch_ids: Optional[list[int]] = Field(default=None, max_length=500)
    subject_employee_ids: Optional[list[int]] = Field(default=None, max_length=500)
    statuses: Optional[list[SubmissionStatusName]] = Field(default=None, max_length=4)
    # on the final score; responses that aren't scored, or still await a
    # grader, are left out whenever one is given
    min_score: Optional[float] = Field(default=None, ge=0, le=100)
    max_score: Optional[float] = Field(default=None, ge=0, le=100)
    # submitted_from <= submitted_at < submitted_to
    submitted_from: Optional[datetime] = None
    submitted_to: Optional[datetime] = None

    @field_validator("question_keys")
    @classmethod
    def _short_keys(cls, v):
        if v and any(len(k) > 32 for k in v):
            raise ValueError("question keys are at most 32 characters")
        return v

    @field_validator("submitted_from", "submitted_to")
    @classmethod
    def _aware(cls, v):
        # without a time zone it is UTC, so the two ends can be compared
        return v.replace(tzinfo=timezone.utc) if v is not None and v.tzinfo is None else v

    @model_validator(mode="after")
    def _ordered_scores(self):
        if self.min_score is not None and self.max_score is not None and self.min_score > self.max_score:
            raise ValueError("min_score can't be above max_score")
        return self

    @model_validator(mode="after")
    def _ordered_dates(self):
        if self.submitted_from and self.submitted_to and self.submitted_from >= self.submitted_to:
            raise ValueError("submitted_from must be before submitted_to")
        return self


class ResultsQuery(CleanModel):
    """Answers of finished submissions, filtered, grouped and aggregated.
    Always limited to the caller's organisation, and to their units unless
    they may see the whole organisation's results (see results.service)."""
    form_id: Optional[int] = None
    filters: ResultsFilters = Field(default_factory=ResultsFilters)
    group_by: list[GroupBy] = Field(default_factory=lambda: ["question_key"], max_length=4)
    measures: list[Measure] = Field(default_factory=lambda: ["count", "submissions"], min_length=1)
    limit: int = Field(default=1000, ge=1, le=5000)

    @model_validator(mode="after")
    def _distinct(self):
        if len(set(self.group_by)) != len(self.group_by):
            raise ValueError("group_by has a repeated entry")
        if len(set(self.measures)) != len(self.measures):
            raise ValueError("measures has a repeated entry")
        if len(_TIME_BUCKETS & set(self.group_by)) > 1:
            raise ValueError("group_by takes one of day, week and month")
        return self


class ResultsResponse(CleanModel):
    # one per group: the group_by values ("period" for a time bucket) and the measures
    rows: list[dict[str, Any]]
    # more groups matched than `limit`
    truncated: bool
    # what the caller's results cover: the whole organisation, or their units
    scope: Literal["organisation", "units"]


# --- per-question summaries (E2.1) ---------------------------------------------


class SummaryQuery(CleanModel):
    form_id: int
    filters: ResultsFilters = Field(default_factory=ResultsFilters)


class ValueCount(CleanModel):
    # an option, "true"/"false", a point ("7"), or "na"
    value: str
    count: int


class NpsSummary(CleanModel):
    promoters: int
    passives: int
    detractors: int
    # % promoters - % detractors, -100 to 100; None without answers
    score: Optional[float] = None


class GridRowSummary(CleanModel):
    row: str
    # column -> answers
    counts: dict[str, int]


class RankSummary(CleanModel):
    """One option of a ranking question (T2.10.9)."""
    option: str
    # responses that ranked it (a top-N ranking leaves some out)
    ranked: int = 0
    # its average place, 1 = first; None when nobody ranked it
    average: Optional[float] = None
    # responses that put it first
    first: int = 0


class QuestionSummary(CleanModel):
    key: str
    field_id: int
    type: str
    question: str
    # submissions that answered it
    answered: int = 0
    # number answers (scale, NPS, rating, number, currency, slider)
    avg: Optional[float] = None
    min: Optional[float] = None
    max: Optional[float] = None
    # answers per value, every value the question offers first, in order
    distribution: Optional[list[ValueCount]] = None
    nps: Optional[NpsSummary] = None
    grid: Optional[list[GridRowSummary]] = None
    # its labels (T2.7.3)
    tags: list[str] = []
    # the latest answers of a text question
    samples: Optional[list[str]] = None
    # a ranking's options, as respondents placed them
    ranking: Optional[list[RankSummary]] = None
    # a picker's answers by code: what each one shows (T2.10.10)
    labels: Optional[dict[str, str]] = None


class SummaryResponse(CleanModel):
    form_id: int
    scope: Literal["organisation", "units"]
    questions: list[QuestionSummary]


# --- overview (T2.7.1) and metrics from tagged questions (T2.7.3) --------------------


class OverviewQuery(CleanModel):
    form_id: int
    filters: ResultsFilters = Field(default_factory=ResultsFilters)


class NpsMetric(CleanModel):
    """Questions tagged nps: % promoters - % detractors, -100 to 100."""
    questions: int
    answers: int
    promoters: int
    passives: int
    detractors: int
    score: Optional[float] = None


class CsatMetric(CleanModel):
    """Questions tagged csat: the % of answers in the top quarter of their
    scale (4-5 of 5, 6-7 of 7), or yes."""
    questions: int
    answers: int
    satisfied: int
    score: Optional[float] = None


class CesMetric(CleanModel):
    """Questions tagged ces (higher is easier): the average on a 1-7 scale,
    and the % of answers in the upper half of theirs."""
    questions: int
    answers: int
    easy: int
    score: Optional[float] = None
    easy_percent: Optional[float] = None


class Metrics(CleanModel):
    # None: no question has the tag
    nps: Optional[NpsMetric] = None
    csat: Optional[CsatMetric] = None
    ces: Optional[CesMetric] = None


class OverviewResponse(CleanModel):
    form_id: int
    scope: Literal["organisation", "units"]
    # attempts begun: public respondents count once they save or submit
    started: int
    # finished: submitted or late
    responses: int
    by_status: dict[SubmissionStatusName, int]
    # responses as a % of started; None without any, or when filtering by status
    completion_rate: Optional[float] = None
    # finished responses with a final score, and their average (0-100)
    scored_responses: int
    average_score: Optional[float] = None
    # the same in points: earned, and possible on average (T2.11.4); None
    # when no scored response has graded questions
    average_points: Optional[float] = None
    average_max_points: Optional[float] = None
    # from opening the form to submitting; None when no response timed it
    timed_responses: int
    average_seconds: Optional[float] = None
    median_seconds: Optional[float] = None
    metrics: Metrics


class FilterOption(CleanModel):
    id: int
    name: str


class FilterOptions(CleanModel):
    """What a form's results can be filtered by: only units, branches and
    employees its responses are about, within what the caller may see."""
    # units, and the units above them
    units: list[FilterOption]
    branches: list[FilterOption]
    employees: list[FilterOption]


# --- export (T2.7.5) -----------------------------------------------------------------


class ExportQuery(CleanModel):
    form_id: int
    filters: ResultsFilters = Field(default_factory=ResultsFilters)
    format: Literal["csv", "xlsx"] = "xlsx"


# --- charts of a form's results (T4.8.1, T4.8.2) -------------------------------------

ChartKind = Literal["average", "bar", "pie", "table", "nps", "answers"]


MOST_QUESTIONS = 1000


class ChartChoices(CleanModel):
    """What is kept on the form, and what is sent to change it: all of it."""
    model_config = ConfigDict(extra="forbid")
    # by question key; an empty list shows none, a question that isn't there its usual charts
    questions: dict[Annotated[str, StringConstraints(max_length=32)], Annotated[list[ChartKind], Field(max_length=6)]] = (
        Field(default_factory=dict, max_length=MOST_QUESTIONS)
    )
    hidden_sections: list[int] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def _once(self):
        self.questions = {key: list(dict.fromkeys(kinds)) for key, kinds in self.questions.items()}
        self.hidden_sections = sorted(set(self.hidden_sections))
        return self


class QuestionCharts(CleanModel):
    key: str
    section_id: Optional[int]
    # what its answers can be shown as, and what they are unless somebody chose
    kinds: list[ChartKind]
    usual: list[ChartKind]
    # what is shown, in this order
    charts: list[ChartKind]


class ChartSection(CleanModel):
    id: int
    title: str
    hidden: bool


class ChartChoicesRead(CleanModel):
    form_id: int
    questions: list[QuestionCharts]
    sections: list[ChartSection]
    can_edit: bool
    # send it back as If-Match to change them
    etag: str
