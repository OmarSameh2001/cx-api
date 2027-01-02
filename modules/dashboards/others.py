"""The sources of charts that aren't forms (E4.6), and who may chart them.

- a workflow's runs and its tasks: workflows:read, as for the list of runs.
  Admins see every unit's; anyone else their own units', as with responses
- a data table: whoever may read its rows (modules/data_tables)
- a dataset: whoever may chart it (modules/datasets)

A dashboards permission never widens any of it. What a workflow's list of runs
doesn't tell of an anonymous response isn't told here: a run has no unit of
its sender's, no duration, and its tasks aren't there at all.
"""

from dataclasses import dataclass
from typing import Any, Iterable, Optional

from sqlalchemy import Boolean, Date, DateTime, Float, Text, and_, case, cast, column, func, or_, table
from sqlalchemy.orm import Session, aliased

from common import i18n
from common.errors import AppError
from modules.auth.dto import EmployeePrincipal
from modules.data_tables import service as tables
from modules.data_tables.model import DataTableRow
from modules.datasets import external
from modules.datasets import service as datasets
from modules.datasets.model import Dataset, DatasetRow
from modules.forms.model import Form
from modules.results import service as results
from modules.results.repository import hides_sender
from modules.schemas.dto import DatasetSource, Source, TableSource, WorkflowSource, WorkflowTasksSource
from modules.submissions import service as submissions
from modules.submissions.model import Submission
from modules.units.model import Unit
from modules.workflow_instances.repository import may_be_listed
from modules.workflow_tasks.model import WorkflowTask
from modules.workflows import repository as workflows_repository
from modules.workflows.model import Workflow, WorkflowInstance

from .rows import Rows, day_of
from .sources import SourceField

COLUMNS = "columns."
MAX_TEXT = 200
# what a dashboard's filters may be on, beside unit and branch
DIMENSIONS = frozenset({
    "started_at", "finished_at", "run_status", "run_outcome", "step", "task_kind", "task_status", "task_outcome",
    "deadline", "opened_at", "decided_at", "due_at", "assignee",
})
_ID_NAMES = {"workflow": "workflow_id", "workflow_tasks": "workflow_id", "table": "table_id", "dataset": "dataset_id"}
_MODELS = {
    "workflow": WorkflowSource, "workflow_tasks": WorkflowTasksSource, "table": TableSource, "dataset": DatasetSource,
}


@dataclass(frozen=True)
class Opened:
    source: Source
    name: str
    rows: Rows
    # the units the rows are limited to; None: no limit, or they belong to none
    units: Optional[set[int]]
    scope: str
    # the outside database the rows are in; None: ours
    target: Optional[external.Target] = None
    # the fields a chart found gone from there (datasets.note_changed)
    lost: frozenset[str] = frozenset()

    @property
    def fields(self) -> dict[str, SourceField]:
        return self.rows.fields


def key_of(source: dict[str, Any]) -> str:
    """"table:4", from a source as it is stored. For a form too: "form:4"."""
    id_name = _ID_NAMES.get(source["type"], "form_id")
    return f"{source['type']}:{source[id_name]}"


def source_of(kind: str, source_id: int) -> Source:
    return _MODELS[kind](type=kind, **{_ID_NAMES[kind]: source_id})


def listed(db: Session, employee: EmployeePrincipal) -> list[tuple[Source, str]]:
    """Every such source the caller may chart, with its name."""
    found: list[tuple[Source, str]] = []
    if "workflows:read" in employee.permissions:
        for id_, name in workflows_repository.published_names(db, employee.organisation_id).items():
            found += [(source_of(kind, id_), name) for kind in ("workflow", "workflow_tasks")]
    found += [(source_of("table", row.id), row.name) for row in tables.readable_tables(db, employee)]
    found += [(source_of("dataset", row.id), row.name) for row in datasets.readable(db, employee)]
    return found


def visible_keys(db: Session, employee: EmployeePrincipal) -> set[str]:
    return {key_of(source.model_dump()) for source, _ in listed(db, employee)}


# --- workflows ---------------------------------------------------------------------


def _choice(name: str, locale: str, values: Iterable[str]) -> SourceField:
    return SourceField(
        name, "choice", label=i18n.t(f"dashboards.field_{name}", locale),
        options=[{"value": v, "label": i18n.t(f"dashboards.{name}_{v}", locale)} for v in values],
    )


def _plain(name: str, type_: str, locale: str) -> SourceField:
    number = type_ == "number"
    return SourceField(
        name, type_, label=i18n.t(f"dashboards.field_{name}", locale), dimension=not number, measure=number,
    )


def _hours(start: Any, end: Any) -> Any:
    return case((end >= start, func.extract("epoch", end - start) / 3600.0))


def _workflow(
    db: Session, employee: EmployeePrincipal, source: WorkflowSource | WorkflowTasksSource, locale: str, timezone: str,
) -> Opened:
    organisation_id = employee.organisation_id
    workflow: Optional[Workflow] = None
    if "workflows:read" in employee.permissions:
        workflow = workflows_repository.get_workflow(db, source.workflow_id, organisation_id)
    if workflow is None:
        raise AppError(404, "workflows.not_found")

    units, scope = results.units_of(employee)
    run, branch = WorkflowInstance, aliased(Unit)
    # of a response nobody may be told the sender of
    hidden = and_(Submission.id.is_not(None), hides_sender())
    unit = case((hidden, Submission.subject_unit_id), else_=run.unit_id)
    joined = (
        run.__table__
        .outerjoin(Submission, and_(Submission.id == run.submission_id, Submission.organisation_id == organisation_id))
        .outerjoin(Form, and_(Form.id == Submission.form_id, Form.organisation_id == organisation_id))
        .outerjoin(branch, and_(
            branch.id == unit, branch.organisation_id == organisation_id, branch.type == "branch",
        ))
    )
    where: list[Any] = [run.organisation_id == organisation_id, run.workflow_id == workflow.id]
    kept = submissions.kept_from_subject(employee)
    if kept is not None:
        where.append(or_(run.submission_id.is_(None), run.submission_id.not_in(kept)))
    if units is not None:
        # by the unit that may be told: one counted for its sender's would tell it
        where.append(unit.in_(sorted(units)))
    places = [SourceField("unit", "unit"), SourceField("branch", "branch")]
    at = {"unit": unit, "branch": branch.id}

    if source.type == "workflow":
        fields = [
            _plain("started_at", "date", locale), _plain("finished_at", "date", locale),
            _choice("run_status", locale, ("running", "waiting", "completed", "failed", "cancelled")),
            _choice("run_outcome", locale, ("completed", "approved", "rejected")),
            *places, _plain("run_hours", "number", locale),
        ]
        columns = {
            **at, "started_at": day_of(run.started_at, timezone), "finished_at": day_of(run.finished_at, timezone),
            "run_status": run.status, "run_outcome": run.outcome,
            # when somebody answered would tell who: only the days, as in the list of runs
            "run_hours": case((hidden, None), else_=_hours(run.started_at, run.finished_at)),
        }
        where.append(may_be_listed())
        rows = Rows({f.name: f for f in fields}, columns, joined, where, record=run.id)
    else:
        task = WorkflowTask
        late = or_(task.overdue_at.is_not(None), task.decided_at > task.due_at)
        names = "employees:read" in employee.permissions
        fields = [
            SourceField("step", "text", label=i18n.t("dashboards.field_step", locale)),
            _choice("task_kind", locale, ("approval", "task", "revision", "form")),
            _choice("task_status", locale, ("pending", "open", "done", "cancelled")),
            _choice("task_outcome", locale, ("approved", "rejected", "done", "resubmitted")),
            _choice("deadline", locale, ("none", "running", "met", "missed")),
            _plain("opened_at", "date", locale), _plain("decided_at", "date", locale), _plain("due_at", "date", locale),
            *places, _plain("task_hours", "number", locale), _plain("late_hours", "number", locale),
            *([_plain("assignee", "employee", locale)] if names else []),
        ]
        columns = {
            **at, "step": task.title, "task_kind": task.kind, "task_status": task.status, "task_outcome": task.outcome,
            "deadline": case(
                (task.due_at.is_(None), "none"), (late, "missed"), (task.decided_at.is_not(None), "met"),
                (task.status.in_(("pending", "open")), "running"),
            ),
            "opened_at": day_of(task.opened_at, timezone), "decided_at": day_of(task.decided_at, timezone),
            "due_at": day_of(task.due_at, timezone), "task_hours": _hours(task.opened_at, task.decided_at),
            "late_hours": _hours(task.due_at, task.decided_at), "assignee": task.assignee_id,
        }
        joined = joined.join(task, and_(task.instance_id == run.id, task.organisation_id == organisation_id))
        where.append(or_(Submission.id.is_(None), ~hides_sender()))
        rows = Rows({f.name: f for f in fields}, columns, joined, where, record=run.id)
    return Opened(source, workflow.name, rows, units, scope)


# --- rows kept as JSON -------------------------------------------------------------


def _field(key: str, label: str, type_: str) -> SourceField:
    shown = "date" if type_ == "datetime" else type_
    # a number may be a year or a code, so it can be grouped by too
    return SourceField(COLUMNS + key, shown, label=label, measure=type_ == "number")


def _stored(data: Any, key: str, type_: str, timezone: str) -> Any:
    """A value of a JSON row; null when it isn't of the column's type, so that
    one such row can't fail the query."""
    value, as_text = data[key], data[key].astext
    if type_ == "number":
        return case((func.jsonb_typeof(value) == "number", cast(as_text, Float)))
    if type_ == "boolean":
        return case((func.jsonb_typeof(value) == "boolean", cast(as_text, Boolean)))
    if type_ == "date":
        return case((as_text.op("~")(r"^\d{4}-\d{2}-\d{2}$"), cast(as_text, Date)))
    if type_ == "datetime":
        moment = cast(as_text, DateTime(timezone=True))
        return case((as_text.op("~")(r"^\d{4}-\d{2}-\d{2}T.*(Z|[+-]\d{2}:\d{2})$"), day_of(moment, timezone)))
    return func.left(as_text, MAX_TEXT)


def _json_rows(model: Any, owner: Any, columns: list[tuple[str, str, str]], timezone: str) -> Rows:
    fields = [_field(*c) for c in columns]
    return Rows(
        {f.name: f for f in fields},
        {f.name: _stored(model.data, key, type_, timezone) for f, (key, _, type_) in zip(fields, columns)},
        model, owner,
    )


def _table(db: Session, employee: EmployeePrincipal, source: TableSource, timezone: str) -> Opened:
    row = tables.get_readable(db, source.table_id, employee)
    # a link is another table's row, which the caller may not be able to read
    columns = [
        (c["key"], c.get("label") or c["key"], c["type"]) for c in row.definition["columns"] if c["type"] != "link"
    ]
    rows = _json_rows(DataTableRow, (
        DataTableRow.organisation_id == employee.organisation_id, DataTableRow.table_id == row.id,
    ), columns, timezone)
    return Opened(source, row.name, rows, None, "organisation")


# --- datasets ----------------------------------------------------------------------


def _outside(row: Dataset, timezone: str) -> Rows:
    mysql = row.kind == "mysql"
    schema, name = external.target_of(row.kind, row.config, None).place
    there = table(name, *(column(c["name"]) for c in row.columns), schema=schema)

    def read(c: dict[str, str]) -> Any:
        value = there.c[c["name"]]
        if c["type"] == "text":
            return func.left(cast(value, Text), MAX_TEXT)
        if c["type"] == "date":
            return func.date(value) if mysql else cast(value, Date)
        return day_of(value, timezone) if c["type"] == "datetime" else value

    fields = [_field(c["key"], c["name"], c["type"]) for c in row.columns]
    return Rows(
        {f.name: f for f in fields}, {f.name: read(c) for f, c in zip(fields, row.columns)}, there, mysql=mysql,
    )


def _dataset(
    db: Session, employee: EmployeePrincipal, source: DatasetSource, timezone: str, *, to_run: bool
) -> Opened:
    row = datasets.get_readable(db, source.dataset_id, employee)
    if row.kind in datasets.DATABASES:
        target = datasets.target_of(row) if to_run else None
        return Opened(source, row.name, _outside(row, timezone), None, "organisation", target, frozenset(
            COLUMNS + d["key"] for d in row.drift if d["problem"] == "missing"
        ) & {COLUMNS + c["key"] for c in row.columns})
    rows = _json_rows(DatasetRow, (
        DatasetRow.organisation_id == employee.organisation_id, DatasetRow.dataset_id == row.id,
    ), [(c["key"], c["name"], c["type"]) for c in row.columns], timezone)
    return Opened(source, row.name, rows, None, "organisation")


def open_source(
    db: Session, employee: EmployeePrincipal, source: Source, *, locale: str = "en", timezone: str = "UTC",
    to_run: bool = False,
) -> Opened:
    """The source, for who may chart it; a 404 for anyone else. `to_run`: with
    what it takes to ask an outside database."""
    if source.type == "table":
        return _table(db, employee, source, timezone)
    if source.type == "dataset":
        return _dataset(db, employee, source, timezone, to_run=to_run)
    return _workflow(db, employee, source, locale, timezone)
