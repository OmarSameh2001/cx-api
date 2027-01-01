import datetime as dt
from typing import Annotated, Any, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from pydantic_core import PydanticCustomError

from common.dto import CleanModel
from modules.schemas.dto import Chart, Dashboard, FieldRef, Query

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
# far enough either way, and safe to turn into a moment in any timezone
Day = Annotated[dt.date, Field(ge=dt.date(1900, 1, 1), le=dt.date(2999, 12, 31))]

MAX_FILTERS = 10
MAX_FILTER_VALUES = 200


class _Body(CleanModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, allow_inf_nan=False)


# --- dashboards --------------------------------------------------------------------


class DashboardCreate(_Body):
    name: Name
    description: Optional[Description] = None
    definition: Dashboard = Field(default_factory=Dashboard)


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
    updated_at: dt.datetime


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


class SourceRead(SourceRef):
    fields: list[SourceField]


class OtherSourceRead(OtherSource):
    fields: list[SourceField]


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


class ResultColumn(BaseModel):
    # a dimension's field or a measure's name
    key: str
    kind: Literal["dimension", "measure"]
    type: FieldKind
    bucket: Optional[str]
    label: str
    options: Optional[list[Option]]


class QueryResult(BaseModel):
    columns: list[ResultColumn]
    rows: list[dict[str, Any]]
    # names of the ids in unit, branch and employee columns
    labels: dict[str, dict[str, str]]
    # there were more rows than the query's limit
    truncated: bool
    # what the rows cover: the whole organisation, or the caller's units
    scope: Literal["organisation", "units"]
    timezone: str
    applied_filters: list[str]


class ReadyMade(SourceRef):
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
