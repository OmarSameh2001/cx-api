"""The other stored documents (query, chart, dashboard, table), the read-only
shape of a form version's snapshot, and what GET /schemas returns.

Query, chart, dashboard and table have no users before E3.8 and T3.4.5, so they
hold only what the plan names. A 1.x change can add optional fields, never
remove one.
"""

from typing import Annotated, Any, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_serializer, model_validator
from pydantic_core import PydanticCustomError

from modules.forms.dto import FieldType, FormType, SectionTarget

from .fields import Document, Label, Name, Part, PartId, Rule, RowId

# a source's field (a question key, "unit", "date") or a measure's name
FieldRef = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*$", max_length=80)]


def _distinct(values: list[str], what: str) -> None:
    if len(set(values)) != len(values):
        raise PydanticCustomError("duplicate_id", "Each {what} needs its own id", {"what": what})


# --- query/1.x (T3.8.3) ---------------------------------------------------------


class FormSource(Part):
    """A form's responses."""
    type: Literal["form"]
    form_id: RowId


class WorkflowSource(Part):
    """The runs of a workflow (E4.6)."""
    type: Literal["workflow"]
    workflow_id: RowId


class WorkflowTasksSource(Part):
    """What a workflow asked people to do: its steps with a person and a deadline."""
    type: Literal["workflow_tasks"]
    workflow_id: RowId


class TableSource(Part):
    """The rows of a data table."""
    type: Literal["table"]
    table_id: RowId


class DatasetSource(Part):
    """Data from outside: a file, a URL or a database (modules/datasets)."""
    type: Literal["dataset"]
    dataset_id: RowId


Source = Annotated[
    Union[FormSource, WorkflowSource, WorkflowTasksSource, TableSource, DatasetSource], Field(discriminator="type"),
]


class Measure(Part):
    name: Name
    agg: Literal["count", "sum", "avg", "min", "max"]
    # what is aggregated; count alone needs none (it counts the rows)
    field: Optional[FieldRef] = None
    label: Label = ""

    @model_validator(mode="after")
    def _field(self):
        if self.agg != "count" and self.field is None:
            raise PydanticCustomError("measure_field", "{agg} needs a field", {"agg": self.agg})
        return self


class Dimension(Part):
    field: FieldRef
    # for a date: what it is grouped by
    bucket: Optional[Literal["day", "week", "month", "quarter", "year"]] = None
    label: Label = ""


class Sort(Part):
    by: FieldRef  # a measure's name or a dimension's field
    direction: Literal["asc", "desc"] = "asc"


class Query(Document):
    schema_: Literal["query/1.0"] = Field(default="query/1.0", alias="schema")
    source: Source
    measures: list[Measure] = Field(min_length=1, max_length=20)
    dimensions: list[Dimension] = Field(default=[], max_length=5)
    filters: Optional[Rule] = None
    sort: list[Sort] = Field(default=[], max_length=5)
    limit: int = Field(default=1000, ge=1, le=10_000)

    @model_validator(mode="after")
    def _names(self):
        _distinct([m.name for m in self.measures], "measure")
        known = {m.name for m in self.measures} | {d.field for d in self.dimensions}
        unknown = next((s.by for s in self.sort if s.by not in known), None)
        if unknown is not None:
            raise PydanticCustomError(
                "sort_by", "Sort by a measure or a dimension of the query, not {by}", {"by": unknown}
            )
        return self


# --- chart/1.x (T3.8.6, T3.8.8) -------------------------------------------------


class Chart(Document):
    schema_: Literal["chart/1.0"] = Field(default="chart/1.0", alias="schema")
    type: Literal["bar", "line", "pie", "table", "kpi"]
    title: Label = ""
    query: Query


# --- dashboard/1.x (T3.8.7, T3.8.9, T3.8.10) ------------------------------------

GRID_COLUMNS = 12


class Widget(Part):
    """A chart and where it sits on the page's grid."""
    id: PartId
    chart: Chart
    x: int = Field(default=0, ge=0, le=GRID_COLUMNS - 1)
    y: int = Field(default=0, ge=0, le=1000)
    w: int = Field(default=6, ge=1, le=GRID_COLUMNS)
    h: int = Field(default=4, ge=1, le=100)

    @model_validator(mode="after")
    def _fits(self):
        if self.x + self.w > GRID_COLUMNS:
            raise PydanticCustomError("widget_width", "A widget can't go past the grid's {n} columns", {"n": GRID_COLUMNS})
        return self


class GlobalFilter(Part):
    """Applies to every widget that has the dimension."""
    id: PartId
    dimension: FieldRef
    label: Label = ""


class Dashboard(Document):
    schema_: Literal["dashboard/1.0"] = Field(default="dashboard/1.0", alias="schema")
    widgets: list[Widget] = Field(default=[], max_length=50)
    filters: list[GlobalFilter] = Field(default=[], max_length=10)

    @model_validator(mode="after")
    def _ids(self):
        _distinct([w.id for w in self.widgets], "widget")
        _distinct([f.id for f in self.filters], "filter")
        return self


# --- table/1.x (T3.4.5) ---------------------------------------------------------


class Column(Part):
    key: Name
    label: Label = ""
    type: Literal["text", "number", "boolean", "date", "datetime", "link"]
    required: bool = False
    # for a link, and only then: the table whose rows it names by their id (E4.3)
    table_id: Optional[RowId] = None

    @model_validator(mode="after")
    def _link(self):
        if (self.type == "link") != (self.table_id is not None):
            raise PydanticCustomError("link_table", "A link column, and only that, names a table in table_id")
        return self

    @model_serializer(mode="wrap")
    def _only_links_have_a_table(self, handler) -> dict[str, Any]:
        # so a table from before links is stored, and compared, as it was
        out = handler(self)
        if out.get("table_id") is None:
            out.pop("table_id", None)
        return out


class Access(Part):
    """Role ids that may read, and write, the rows."""
    read: list[RowId] = Field(default=[], max_length=100)
    write: list[RowId] = Field(default=[], max_length=100)


class Table(Document):
    schema_: Literal["table/1.0"] = Field(default="table/1.0", alias="schema")
    columns: list[Column] = Field(min_length=1, max_length=100)
    access: Access = Field(default_factory=Access)

    @model_validator(mode="after")
    def _keys(self):
        _distinct([c.key for c in self.columns], "column")
        return self


# --- form-version/1.x -----------------------------------------------------------
# Describes forms.service.snapshot_of as it is stored, never used to write one.
# Old versions lack newer keys and may hold legacy branching, so extra keys are
# allowed and only what every snapshot has is required.


class SnapshotRoute(BaseModel):
    when: Rule
    to: SectionTarget


class SnapshotSection(BaseModel):
    id: int
    title: Optional[str] = None
    description: Optional[str] = None
    order: int = 0
    score_weight: float = 1.0
    next_section_id: Optional[SectionTarget] = None
    routes: Optional[list[SnapshotRoute]] = None


class SnapshotField(BaseModel):
    id: int
    key: Optional[str] = None
    question: str
    type: FieldType
    options: Optional[list[str]] = None
    right_answer: Optional[str] = None
    order: int = 0
    help_text: Optional[str] = None
    is_required: bool = False
    score_weight: float = 0.0
    section_id: Optional[int] = None
    # legacy: answer -> section, from before sections had routes
    branching: Optional[dict[str, SectionTarget]] = None
    visible_if: Optional[Rule] = None
    # left open: stored configs may predate today's per-type schemas
    config: Optional[dict[str, Any]] = None
    scoring: Optional[dict[str, Any]] = None
    tags: Optional[list[str]] = None


class FormVersionSnapshot(BaseModel):
    type: FormType
    sections: Optional[list[SnapshotSection]] = None
    scoring: Optional[dict[str, Any]] = None
    fields: list[SnapshotField]


# --- the registry ---------------------------------------------------------------


class SchemaRead(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    name: str
    version: str
    read_only: bool
    schema_: dict[str, Any] = Field(alias="schema")


class SchemaList(BaseModel):
    schemas: list[SchemaRead]
