import datetime as dt
from typing import Annotated, Any, Literal, Optional, Union

from pydantic import (
    BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, StringConstraints, model_validator,
)
from pydantic_core import PydanticCustomError

from common.dto import CleanModel
from modules.schemas.dto import CalculatedMeasure, Chart, Dashboard, FieldRef, Query
from modules.schemas.fields import RowId

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
# far enough either way, and safe to turn into a moment in any timezone
Day = Annotated[dt.date, Field(ge=dt.date(1900, 1, 1), le=dt.date(2999, 12, 31))]

MAX_FILTERS = 10
MAX_FILTER_VALUES = 200


# who may open a dashboard beside its maker, admins and those it is shared with:
# nobody, or whoever sees one of its sources (T4.7.5)
Visibility = Literal["private", "data"]
ShareKind = Literal["role", "employee", "unit"]

MAX_SHARES = 100


class _Body(CleanModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, allow_inf_nan=False)


# --- dashboards --------------------------------------------------------------------


class DashboardCreate(_Body):
    name: Name
    description: Optional[Description] = None
    definition: Dashboard = Field(default_factory=Dashboard)
    visibility: Visibility = "private"


class DashboardUpdate(_Body):
    """Only what is sent changes. The name and the definition can't be null."""
    name: Name = ""
    description: Optional[Description] = None
    definition: Dashboard = None


class DashboardSummary(BaseModel):
    id: int
    name: str
    description: Optional[str]
    # the widgets the caller can see, not how many there are
    widget_count: int
    created_by_me: bool
    updated_at: dt.datetime
    can_edit: bool
    can_delete: bool
    can_share: bool
    visibility: Visibility
    # by name, by role or by unit
    shared_with_me: bool


class DashboardRead(BaseModel):
    id: int
    name: str
    description: Optional[str]
    # as the caller sees it: a widget on a form they can't see is only
    # {id, x, y, w, h, locked: true}
    definition: dict[str, Any]
    # send it back as If-Match to change the dashboard
    etag: str
    can_edit: bool
    can_delete: bool
    can_share: bool
    # as a PNG or PDF: only where a worker draws them
    can_export: bool
    visibility: Visibility
    updated_at: dt.datetime


# --- sharing (T4.7.5) --------------------------------------------------------------


class Share(_Body):
    kind: ShareKind
    # a unit stands for the units under it too
    id: RowId
    can_edit: bool = False


class SharingUpdate(_Body):
    """All of it: who isn't in `shares` no longer has it."""
    visibility: Visibility
    shares: list[Share] = Field(max_length=MAX_SHARES)

    @model_validator(mode="after")
    def _each_once(self):
        if len({(s.kind, s.id) for s in self.shares}) != len(self.shares):
            raise PydanticCustomError("duplicate_share", "A dashboard is shared with each role, person or unit once")
        return self


class ShareRead(BaseModel):
    kind: ShareKind
    id: int
    # null: one the caller may not read, such as a person without employees:read
    name: Optional[str]
    can_edit: bool


class SharingRead(BaseModel):
    visibility: Visibility
    shares: list[ShareRead]
    # what the caller may add: those they may read
    kinds: list[ShareKind]
    # send it back as If-Match to change it
    etag: str


# --- sources -----------------------------------------------------------------------


class SourceRef(BaseModel):
    form_id: int
    name: str


class OtherSource(BaseModel):
    # as a query names it: {"type": "table", "table_id": 4}
    source: dict[str, Any]
    name: str


class SourceList(BaseModel):
    items: list[SourceRef]
    # workflows, data tables and datasets (E4.6)
    others: list[OtherSource] = []


class Option(BaseModel):
    value: Union[int, str]
    label: str


FieldKind = Literal["date", "unit", "branch", "employee", "status", "choice", "boolean", "number", "text"]


class SourceField(BaseModel):
    field: str
    # a question's own text; empty for the fields every form has
    label: str
    type: FieldKind
    dimension: bool
    measure: bool
    # an answer may be several values: a response counts under each
    multiple: bool
    options: Optional[list[Option]]
    question_type: Optional[str]


class MeasureCreate(_Body):
    name: Name
    definition: CalculatedMeasure


class MeasureUpdate(_Body):
    """Only what is sent changes; its source never does."""
    name: Name = ""
    definition: CalculatedMeasure = None


class MeasureRead(BaseModel):
    """A calculated measure (T4.7.1)."""
    id: int
    name: str
    definition: dict[str, Any]
    # whoever made it, and admins: it changes every chart that uses it
    can_edit: bool
    etag: str


class SourceRead(SourceRef):
    fields: list[SourceField]
    measures: list[MeasureRead] = []


class OtherSourceRead(OtherSource):
    fields: list[SourceField]
    measures: list[MeasureRead] = []


class LostField(BaseModel):
    field: str
    # what it was called, when that is known
    label: str


class BrokenWidget(BaseModel):
    """A chart that can't be drawn from its source as it is now (T4.6.7)."""
    dashboard_id: int
    dashboard: str
    widget_id: str
    title: str
    source_name: str
    # what it asks for that is gone; empty when a field is of another type now
    missing: list[LostField]


class BrokenWidgets(BaseModel):
    items: list[BrokenWidget]


# --- queries -----------------------------------------------------------------------


class FilterValue(_Body):
    """A global filter's value: `values`, or `from`/`to` for submitted_at."""
    dimension: FieldRef
    values: Optional[list[Any]] = Field(default=None, min_length=1, max_length=MAX_FILTER_VALUES)
    from_: Optional[Day] = Field(default=None, alias="from")
    to: Optional[Day] = None

    @model_validator(mode="after")
    def _fits(self):
        dated = self.from_ is not None or self.to is not None
        if dated != (self.dimension == "submitted_at") or dated == (self.values is not None):
            raise PydanticCustomError("filter_value", "submitted_at takes from and to, the others take values")
        return self


class QueryRun(_Body):
    query: Query
    filters: list[FilterValue] = Field(default=[], max_length=MAX_FILTERS)
    # for a map: also where the units are
    places: bool = False


class At(_Body):
    """One mark of a chart, by its value of a dimension: an option, an id, the
    first day of a period; null for no answer."""
    field: FieldRef
    value: Union[StrictBool, StrictInt, StrictFloat, StrictStr, None]


class RecordsRun(_Body):
    """What is behind a chart, or one mark of it (T4.7.4)."""
    query: Query
    filters: list[FilterValue] = Field(default=[], max_length=MAX_FILTERS)
    at: list[At] = Field(default=[], max_length=5)
    limit: int = Field(default=20, ge=1, le=50)
    offset: int = Field(default=0, ge=0, le=10_000)


class Record(BaseModel):
    """A response or a run, as its own list tells it."""
    id: int
    name: str
    status: str
    # when it was sent, or started
    at: Optional[dt.datetime]
    # a run's; nothing of a response
    outcome: Optional[str] = None
    # a response's, when it may be told: who sent it, and its score
    sender: Optional[str] = None
    anonymous: bool = False
    score: Optional[float] = None


class Records(BaseModel):
    kind: Literal["submission", "workflow_instance"]
    items: list[Record]
    total: int
    limit: int
    offset: int
    # there are more than are looked for
    truncated: bool


class ResultColumn(BaseModel):
    # a dimension's field or a measure's name
    key: str
    kind: Literal["dimension", "measure"]
    type: FieldKind
    bucket: Optional[str]
    label: str
    options: Optional[list[Option]]


class UnitPlace(BaseModel):
    latitude: float
    longitude: float


class QueryResult(BaseModel):
    columns: list[ResultColumn]
    rows: list[dict[str, Any]]
    # names of the ids in unit, branch and employee columns
    labels: dict[str, dict[str, str]]
    # where the units and branches in the rows are, by id, if asked for and known
    places: dict[str, UnitPlace] = {}
    # there were more rows than the query's limit
    truncated: bool
    # what the rows cover: the whole organisation, or the caller's units
    scope: Literal["organisation", "units"]
    timezone: str
    applied_filters: list[str]


class ReadyMade(SourceRef):
    definition: dict[str, Any]


class ReadyMadeWorkflow(BaseModel):
    workflow_id: int
    name: str
    definition: dict[str, Any]


# --- saved queries -----------------------------------------------------------------


class SavedQueryCreate(_Body):
    name: Name
    definition: Chart


class SavedQueryRead(BaseModel):
    id: int
    name: str
    # None: of another source, which the definition names
    form_id: Optional[int]
    definition: dict[str, Any]
    created_by_me: bool
    can_delete: bool


class SavedQueryList(BaseModel):
    items: list[SavedQueryRead]


# --- links, files, schedules and snapshots (E4.9) -------------------------------------


class LinkCreate(_Body):
    days: int = Field(default=7, ge=1, le=90)


class LinkRead(BaseModel):
    id: int
    # the end of the address: /visualisation/shared/<token>
    token: str
    expires_at: dt.datetime
    created_at: dt.datetime
    created_by_me: bool
    # false: who made it may not share the dashboard any more, so it opens nothing
    works: bool


class LinkList(BaseModel):
    items: list[LinkRead]


class FileCreate(_Body):
    format: Literal["png", "pdf"]
    # the filters, as the page's address holds them
    query: str = Field(default="", max_length=2000)


class FileRead(BaseModel):
    id: int
    format: str
    status: Literal["pending", "running", "done", "failed"]


class ScheduleWrite(_Body):
    frequency: Literal["daily", "weekly", "monthly"]
    # of the week, 0 is Monday; of the month, 1 to 28, which every month has
    day: Optional[StrictInt] = None
    hour: StrictInt = Field(ge=0, le=23)
    period: Literal["all", "day", "week", "month"] = "all"
    recipient_ids: list[RowId] = Field(min_length=1, max_length=50)
    is_active: StrictBool = True

    @model_validator(mode="after")
    def _fits(self):
        low, high = {"daily": (None, None), "weekly": (0, 6), "monthly": (1, 28)}[self.frequency]
        fits = self.day is None if low is None else self.day is not None and low <= self.day <= high
        if not fits:
            raise PydanticCustomError("schedule_day", "A weekly schedule takes a day from 0 to 6, a monthly one from 1 to 28, a daily one none")
        self.recipient_ids = list(dict.fromkeys(self.recipient_ids))
        return self


class RecipientRead(BaseModel):
    id: int
    # null: one the caller may not read
    name: Optional[str]


class ScheduleRead(BaseModel):
    id: int
    frequency: str
    day: Optional[int]
    hour: int
    period: str
    recipients: list[RecipientRead]
    is_active: bool
    next_run_at: Optional[dt.datetime]
    last_run_at: Optional[dt.datetime]
    timezone: str
    # somebody it is for can't open the dashboard, so gets nothing; not who
    some_skipped: bool


class ScheduleList(BaseModel):
    items: list[ScheduleRead]
    timezone: str


class SnapshotRead(BaseModel):
    id: int
    dashboard_id: int
    name: str
    taken_at: dt.datetime
    period_from: Optional[dt.date]
    period_to: Optional[dt.date]
    definition: dict[str, Any]
    # by widget; null: it couldn't be worked out. A locked one isn't there
    results: dict[str, Optional[QueryResult]]
