"""Dashboards on form responses (E3.8) and on other sources (E4.6, others.py): who may see them, what they hold, and
the queries behind their charts.

Two separate questions:
- the dashboards permissions say who may open, change and delete dashboards;
- whose responses a chart shows is the results rule, unchanged
  (results.service.scope_of): admins and a form's creator see every unit,
  submissions:read sees the caller's own units, anyone else sees none. A
  dashboards permission never widens it.

So two people can open the same dashboard and see different numbers, and a
widget on a form the caller can't see is only a locked place. The
organisation, units and permissions always come from the token.

Who opens a dashboard (T4.7.5): its maker, admins, those it is shared with
(sharing.py) and, when it is open to "data", whoever sees one of its sources.
Sharing says nothing about data: what is shared with somebody who sees none of
its sources is a page of locked places to them.
"""

import math
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Iterable, NamedTuple, Optional, Sequence
from zoneinfo import ZoneInfo

from fastapi import status
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from common.dto import Page
from common.errors import AppError
from common.fingerprint import fingerprint, wanted_by
from config import DashboardsEnv
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.calendars import service as calendars
from modules.datasets import service as datasets
from modules.employees import repository as employees_repository
from modules.forms import access as form_access
from modules.forms import behaviour
from modules.forms import repository as forms_repository
from modules.forms.dto import is_scored
from modules.forms.logic import OTHER
from modules.forms.service import lookup_labeller, published
from modules.results import repository as results_repository
from modules.results import service as results
from modules.results import charts as results_charts
from modules.results.dto import ResultsFilters
from modules.schemas.dto import CalculatedMeasure, Chart, Dashboard as DashboardDocument, Query
from modules.units import repository as units_repository

from . import cache, compiler, others, ready_made, repository, sources
from . import rows as other_rows
from .calculated import Plan, expand, put_together
from .dto import (
    BrokenWidget, BrokenWidgets, LostField, OtherSource, OtherSourceRead,
    DashboardCreate, DashboardRead, DashboardSummary, DashboardUpdate, FilterValue, MeasureRead, QueryResult, QueryRun,
    ReadyMade, ReadyMadeWorkflow, ResultColumn, SavedQueryCreate, SavedQueryList, SavedQueryRead, SourceField,
    SourceList, SourceRead, SourceRef, UnitPlace,
)
from .model import CalculatedMeasure as MeasureRow, Dashboard, SavedQuery

# what Postgres answers when a statement runs into its timeout
QUERY_CANCELED = "57014"
# the sources whose changes are events, which clear the answers kept (handlers.py).
# Rows of tables and datasets change without one
CLEARED = ("form", "workflow", "workflow_tasks")

Fields = dict[str, sources.SourceField]


# --- what the caller can see -------------------------------------------------------


def _sees_every_form(employee: EmployeePrincipal) -> bool:
    """Could run a query on any form of the organisation (results.scope_of);
    others only on the forms they made."""
    return form_access.can_review_all(employee)


def _holds(employee: EmployeePrincipal, action: str) -> bool:
    return f"dashboards:{action}" in employee.permissions


def _visible_forms(db: Session, employee: EmployeePrincipal, form_ids: Iterable[int]) -> Optional[set[int]]:
    """Which of these forms the caller can see; None: all of them."""
    if _sees_every_form(employee):
        return None
    return repository.forms_created_by(db, form_ids, employee.organisation_id, employee.id)


class _Visible(NamedTuple):
    """What the caller can see: these forms (None: all), and these other sources."""
    forms: Optional[set[int]]
    keys: frozenset[str] = frozenset()
    # an admin: also what is on a source that was deleted, which nobody else
    # could open, mend or delete once its maker has left
    everything: bool = False
    # the dashboards shared with them, and whether they may edit each
    shared: dict[int, bool] = {}


def _visible(db: Session, employee: EmployeePrincipal, dashboards: Iterable[Dashboard]) -> _Visible:
    """Of the sources behind these dashboards."""
    dashboards = list(dashboards)
    keys = {key for row in dashboards for key in row.source_keys or ()}
    return _Visible(
        _visible_forms(db, employee, [form_id for row in dashboards for form_id in row.form_ids]),
        frozenset(keys & others.visible_keys(db, employee)) if keys else frozenset(),
        employee.is_admin,
        repository.shared_with(
            db, [row.id for row in dashboards], employee.organisation_id, employee_id=employee.id,
            role_id=employee.role_id, unit_id=employee.unit_id,
        ),
    )


def _sees(visible: _Visible, source: dict[str, Any]) -> bool:
    if visible.everything:
        return True
    if source["type"] == "form":
        return visible.forms is None or source["form_id"] in visible.forms
    return others.key_of(source) in visible.keys


def _opens(row: Dashboard, visible: _Visible, employee: EmployeePrincipal) -> bool:
    """Whoever made it or has it shared with them, and if it is open to "data",
    whoever sees one of its sources. One without any is open to who sees every form."""
    if visible.everything or row.created_by == employee.id or row.id in visible.shared:
        return True
    if row.visibility != "data":
        return False
    if visible.keys & set(row.source_keys or ()):
        return True
    if visible.forms is None:
        return bool(row.form_ids) or not row.source_keys
    return bool(visible.forms & set(row.form_ids))


def _source(
    db: Session, employee: EmployeePrincipal, form_id: int, locale: str = "en"
) -> tuple[Any, Fields, Optional[set[int]], str]:
    """(form, its fields, the units the caller's data is limited to, scope).
    Raises as results do unless the caller can see the form."""
    form, units, scope = results.scope_of(db, employee=employee, form_id=form_id)
    offered = sources.merge_offered(repository.offered_choices(db, form.id, employee.organisation_id))
    return form, sources.fields_of(form, offered, locale), units, scope


# --- sources -----------------------------------------------------------------------


def list_sources(db: Session, employee: EmployeePrincipal) -> SourceList:
    only = None if _sees_every_form(employee) else employee.id
    rows = repository.list_forms(db, employee.organisation_id, created_by=only)
    return SourceList(
        items=[SourceRef(form_id=form_id, name=name) for form_id, name in rows],
        others=[OtherSource(source=source.model_dump(), name=name) for source, name in others.listed(db, employee)],
    )


def get_source(db: Session, form_id: int, employee: EmployeePrincipal, *, locale: str) -> SourceRead:
    form, fields, _, _ = _source(db, employee, form_id, locale)
    return SourceRead(
        form_id=form.id, name=form.name, fields=_told(fields), measures=_measures(db, employee, form_id=form.id),
    )


def _told(fields: Fields) -> list[SourceField]:
    return [
        SourceField(
            field=f.name, label=f.label, type=f.type, dimension=f.dimension, measure=f.measure, multiple=f.multiple,
            options=f.options, question_type=f.question_type,
        )
        for f in fields.values()
    ]


def get_other_source(
    db: Session, kind: str, source_id: int, employee: EmployeePrincipal, *, locale: str
) -> OtherSourceRead:
    opened = others.open_source(db, employee, others.source_of(kind, source_id), locale=locale)
    source = opened.source.model_dump()
    return OtherSourceRead(
        source=source, name=opened.name, fields=_told(opened.fields),
        measures=_measures(db, employee, source_key=others.key_of(source)),
    )


# --- calculated measures (T4.7.1; changed in measures.py) ----------------------------


def may_change_measure(row: MeasureRow, employee: EmployeePrincipal) -> bool:
    """Whoever made it, and admins: it changes every chart that uses it."""
    return _holds(employee, "update") and (employee.is_admin or row.created_by == employee.id)


def read_measure(row: MeasureRow, employee: EmployeePrincipal) -> MeasureRead:
    return MeasureRead(
        id=row.id, name=row.name, definition=row.definition, can_edit=may_change_measure(row, employee),
        etag=fingerprint({"name": row.name, "definition": row.definition}),
    )


def _measures(db: Session, employee: EmployeePrincipal, **of: Any) -> list[MeasureRead]:
    """Of a source the caller can see."""
    return [read_measure(row, employee) for row in repository.list_measures(db, employee.organisation_id, **of)]


def source_columns(source: Any) -> dict[str, Any]:
    """How a source is kept beside a query or a measure: its form, or its key."""
    if source.type == "form":
        return {"form_id": source.form_id}
    return {"source_key": others.key_of(source.model_dump())}


def _used(db: Session, query: Query, organisation_id: int) -> dict[int, MeasureRow]:
    ids = [m.measure_id for m in query.measures if m.measure_id is not None]
    return repository.measures_by_id(db, organisation_id, ids, **source_columns(query.source)) if ids else {}


def plan_of(db: Session, query: Query, organisation_id: int, *, path: str = "query") -> Plan:
    """The query with its calculated measures taken apart; a 422 when one
    isn't there, or is of another source."""
    found = _used(db, query, organisation_id)
    return expand(query, {i: CalculatedMeasure.model_validate(row.definition) for i, row in found.items()}, path=path)


def measure_names(db: Session, query: Query, organisation_id: int) -> dict[int, str]:
    return {i: row.name for i, row in _used(db, query, organisation_id).items()}


def _place(db: Session, form, fields: Fields, units: Optional[set[int]]) -> Optional[str]:
    """What a chart of the responses the caller may see can be split by:
    "branch", "unit" or neither. Asked like any chart, so only a unit that
    may be shown counts."""
    if units is not None and not units:
        return None
    query = Query(
        source={"type": "form", "form_id": form.id}, measures=[{"name": "responses", "agg": "count"}],
        dimensions=[{"field": "unit"}, {"field": "branch"}], filters={"not": [{"empty": [{"var": "unit"}]}]},
        limit=10_000,
    )
    rows = run_rows(db, compiler.compile_query(query, fields, _scope(form, units)))
    return "branch" if any(row["d1"] is not None for row in rows) else "unit" if rows else None


def _decided(db: Session, form, fields: Fields, units: Optional[set[int]]) -> bool:
    """Whether a response the caller may see has a decision to time. Asked like
    any chart, so only the caller's own responses count."""
    if units is not None and not units:
        return False
    query = Query(
        source={"type": "form", "form_id": form.id},
        measures=[{"name": "decided", "agg": "count", "field": "decision_hours"}],
    )
    rows = run_rows(db, compiler.compile_query(query, fields, _scope(form, units)))
    return bool(rows) and (rows[0]["m0"] or 0) > 0


def get_ready_made(db: Session, form_id: int, employee: EmployeePrincipal, *, locale: str) -> ReadyMade:
    form, fields, units, _ = _source(db, employee, form_id, locale)
    view = published(form) or form
    # whom the responses the caller may see are about
    found = results.filter_options(db, employee=employee, form_id=form.id)
    subject = behaviour.settings_of(form).subject
    definition = ready_made.build(
        form.id, fields, scored=is_scored(view.type, view.scoring), locale=locale,
        place=_place(db, form, fields, units), decided=_decided(db, form, fields, units),
        employees=bool(found.employees) or (subject is not None and subject.employee != "off"),
        chosen=results_charts.chosen_for(form),
    )
    return ReadyMade(form_id=form.id, name=form.name, definition=definition.to_json())


def get_ready_made_workflow(
    db: Session, workflow_id: int, employee: EmployeePrincipal, *, locale: str
) -> ReadyMadeWorkflow:
    """Its approval times, missed deadlines and open tasks (T4.7.7)."""
    opened = others.open_source(db, employee, others.source_of("workflow_tasks", workflow_id), locale=locale)
    definition = ready_made.build_workflow(workflow_id, people="assignee" in opened.fields, locale=locale)
    return ReadyMadeWorkflow(workflow_id=workflow_id, name=opened.name, definition=definition.to_json())


# --- running a query ---------------------------------------------------------------


def _scope(form, units: Optional[set[int]], timezone: str = "UTC") -> compiler.Scope:
    return compiler.Scope(
        organisation_id=form.organisation_id, form_id=form.id, unit_ids=None if units is None else sorted(units),
        attempt_policy=results.policy_of(form), timezone=timezone,
    )


def _between(wanted: FilterValue, timezone: str) -> list[Any]:
    """Both days included, as the organisation's calendar has them."""
    def start_of(day: date) -> datetime:
        return datetime.combine(day, time.min, ZoneInfo(timezone))

    return results_repository.submission_conditions(
        submitted_from=start_of(wanted.from_) if wanted.from_ else None,
        submitted_to=start_of(wanted.to + timedelta(days=1)) if wanted.to else None,
    )


class Prepared(NamedTuple):
    """A question somebody may ask, before it is compiled."""
    plan: Plan
    fields: Fields
    # a form, or another source
    form: Any
    opened: Optional[others.Opened]
    units: Optional[set[int]]
    scope: str
    timezone: str
    filters: list[tuple[sources.SourceField, list[Any]]]
    conditions: list[Any]
    # the filters this source has the dimension of
    applied: list[str]
    # no unit is left: there are no rows, and nothing to ask
    nothing: bool

    def statement(self, at: Optional[dict[str, Any]] = None):
        """The chart's rows; with `at`, the ids of the records behind that mark."""
        if self.opened is not None:
            return other_rows.compile_rows(self.plan, self.opened.rows, filters=self.filters, at=at)
        return compiler.compile_query(
            self.plan, self.fields, _scope(self.form, self.units, self.timezone), filters=self.filters,
            conditions=self.conditions, at=at,
        )


def prepare(
    db: Session, query: Query, wanted_filters: Sequence[FilterValue], employee: EmployeePrincipal, *, locale: str
) -> Prepared:
    """Raises unless the caller may see the source."""
    organisation_id = employee.organisation_id
    timezone = calendars.for_organisation(db, organisation_id).timezone
    form = opened = None
    if query.source.type == "form":
        form, fields, units, scope = _source(db, employee, query.source.form_id, locale)
    else:
        opened = others.open_source(
            db, employee, query.source, locale=locale, timezone=timezone, to_run=True,
        )
        fields, units, scope = opened.fields, opened.units, opened.scope

    applied: list[str] = []
    conditions: list[Any] = []
    filters: list[tuple[sources.SourceField, list[Any]]] = []
    within = units  # what a unit filter leaves of them
    for i, wanted in enumerate(wanted_filters):
        f = fields.get(wanted.dimension)
        if f is None or not f.dimension:
            continue  # this source doesn't have it
        if f.name not in applied:
            applied.append(f.name)
        if f.name == "submitted_at":
            conditions += _between(wanted, timezone)
            continue
        values = compiler.literals(f, wanted.values, f"filters[{i}].values")
        if f.name == "unit":
            # with the units under them. It tests the unit shown, beside the
            # caller's limit and never in its place: a filter that found an
            # anonymous response by its sender's unit would tell that unit
            asked = results.wanted_units(db, organisation_id=organisation_id, filters=ResultsFilters(
                unit_ids=values, include_sub_units=True,
            ))
            within = asked if within is None else within & asked
            values = sorted(asked)
        filters.append((f, values))
    return Prepared(
        plan_of(db, query, organisation_id), fields, form, opened, units, scope, timezone, filters, conditions,
        applied, nothing=within is not None and not within,
    )


def run_query(db: Session, payload: QueryRun, employee: EmployeePrincipal, *, locale: str) -> QueryResult:
    asked, rows, truncated = work_out(db, payload.query, payload.filters, employee, locale=locale)
    return tell(db, payload.query, asked, rows, truncated, employee, locale=locale, with_places=payload.places)


def work_out(
    db: Session, query: Query, filters: Sequence[FilterValue], employee: EmployeePrincipal, *, locale: str
) -> tuple[Prepared, list[dict[str, Any]], bool]:
    """The query's rows, with ids and no names, and whether there were more."""
    asked = prepare(db, query, filters, employee, locale=locale)
    statement = asked.statement()
    found = [] if asked.nothing else _ask(db, asked, statement, employee)
    return asked, *put_together(asked.plan, found)


def tell(
    db: Session, query: Query, asked: Prepared, rows: list[dict[str, Any]], truncated: bool,
    employee: EmployeePrincipal, *, locale: str, with_places: bool,
) -> QueryResult:
    """Those rows with the names of what is in them."""
    return _result(
        db, query, asked.fields, rows, organisation_id=employee.organisation_id, locale=locale,
        with_places=with_places, names=measure_names(db, query, employee.organisation_id),
        truncated=truncated, scope=asked.scope, timezone=asked.timezone, applied_filters=asked.applied,
    )


def _ask(db: Session, asked: Prepared, statement, employee: EmployeePrincipal) -> list[dict[str, Any]]:
    """The statement's rows, from the database they are in, or as they were
    kept (cache.py): only answers that an event clears."""
    opened = asked.opened
    if opened is not None and opened.target is not None:
        db.rollback()  # gives our connection back while the other database works
        try:
            found = datasets.run(opened.target, statement, employee.organisation_id)
        except AppError as exc:
            if exc.code == "datasets.outside_changed":
                datasets.note_changed(db, opened.source.dataset_id, employee)
            raise
        if opened.lost & set(_wanted(asked.plan)):
            datasets.note_changed(db, opened.source.dataset_id, employee)  # it is back
        return _plain(found)
    if asked.plan.source.type not in CLEARED or not cache.is_on():
        return _plain(run_rows(db, statement))
    place = cache.Place(
        employee.organisation_id, statement, repository.anonymous_forms(db, employee.organisation_id),
    )
    if place.rows is None:
        place.rows = _plain(run_rows(db, statement))
        place.keep(place.rows)
    return place.rows


def _plain(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{name: _plain_value(value) for name, value in row.items()} for row in rows]


def _plain_value(value: Any) -> Any:
    """What JSON has: another database's numbers may be exact, or not one."""
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value.isoformat() if isinstance(value, date) else value


def run_rows(db: Session, statement) -> list[dict[str, Any]]:
    try:
        return repository.run_chart(db, statement, timeout_ms=DashboardsEnv.DASHBOARD_QUERY_TIMEOUT_MS)
    except DBAPIError as exc:
        # nothing more can run in the transaction it failed in
        db.rollback()
        if getattr(exc.orig, "pgcode", None) == QUERY_CANCELED:
            raise AppError(status.HTTP_504_GATEWAY_TIMEOUT, "dashboards.query_timeout") from None
        raise


def _result(
    db: Session, query: Query, fields: Fields, rows: list[dict[str, Any]], *, organisation_id: int, locale: str,
    names: dict[int, str], with_places: bool, **said: Any,
) -> QueryResult:
    """`names`: of the calculated measures it uses."""
    places: dict[str, UnitPlace] = {}
    columns: list[ResultColumn] = []
    labels: dict[str, dict[str, str]] = {}
    keys: dict[str, str] = {}
    label_of = lookup_labeller(db, organisation_id, locale)
    for i, d in enumerate(query.dimensions):
        f, column = fields[d.field], f"d{i}"
        keys[column] = d.field
        found = list(dict.fromkeys(row[column] for row in rows if row[column] is not None))
        options = f.options
        if f.question_type == "lookup":
            # what the codes in the rows stand for: the whole list may be long
            options = [{"value": code, "label": str(label_of(f, code))} for code in found]
        elif OTHER in found and all(o["value"] != OTHER for o in options or []):
            # texts typed while an earlier version took them
            options = [*(options or []), {"value": OTHER, "label": sources.other_label(locale)}]
        if f.type in ("unit", "branch", "employee"):
            people = f.type == "employee"
            called = (employees_repository if people else units_repository).names_in_organisation(
                db, found, organisation_id
            )
            labels[d.field] = {str(id_): name for id_, name in called.items()}
            if with_places and not people:
                places |= {
                    str(id_): UnitPlace(latitude=latitude, longitude=longitude)
                    for id_, (latitude, longitude)
                    in units_repository.places_in_organisation(db, found, organisation_id).items()
                }
        columns.append(ResultColumn(
            key=d.field, kind="dimension", type=f.type, label=d.label or f.label, options=options,
            bucket=(d.bucket or "day") if f.type == "date" else None,
        ))
    for i, m in enumerate(query.measures):
        keys[f"m{i}"] = m.name
        columns.append(ResultColumn(
            key=m.name, kind="measure", type="number", bucket=None, options=None,
            label=m.label or (fields[m.field].label if m.field else names.get(m.measure_id, "")),
        ))
    return QueryResult(
        columns=columns, labels=labels, places=places, **said,
        rows=[{key: row[name] for name, key in keys.items()} for row in rows],
    )


# --- checking a chart before it is saved -------------------------------------------


# 0 to 10, and no answer
NPS_ROWS = 12


def _ensure_shape(chart: Chart, fields: Fields, path: str) -> None:
    """That a chart of this type can draw the query's rows."""
    dimensions, measures = chart.query.dimensions, chart.query.measures
    first = fields[dimensions[0].field] if dimensions else None
    shape = (len(dimensions), len(measures))
    # parts of a whole, or steps of a way, are amounts that add up
    amounts = all(m.agg in ("count", "sum") for m in measures)
    if chart.type == "kpi":
        fits = not dimensions and len(measures) == 1
    elif chart.type == "stacked_bar":
        fits = shape == (2, 1) and amounts and not fields[dimensions[1].field].multiple
    elif chart.type == "nps":
        # worked out from how many gave each point, so none of them may be cut off
        whole = chart.query.limit >= NPS_ROWS and measures[0].agg == "count" and measures[0].field is None
        fits = shape == (1, 1) and whole and first.question_type == "nps"
    elif chart.type == "heatmap":
        fits = shape == (2, 1)
    elif chart.type == "funnel":
        # a step per value, or per measure
        fits = (shape == (1, 1) and amounts and not first.multiple) or (not dimensions and 2 <= len(measures) <= 10)
    elif chart.type == "scatter":
        fits = shape == (1, 2)
    elif chart.type == "map":
        fits = shape == (1, 1) and first.type in ("unit", "branch")
    elif chart.type == "pie":
        fits = len(dimensions) == 1 and len(measures) == 1 and not first.multiple
    elif chart.type == "table":
        fits = True
    else:  # bar and line; a second dimension is the series
        fits = len(dimensions) == 1 or (len(dimensions) == 2 and len(measures) == 1)
        fits = fits and (chart.type == "bar" or first.type == "date")
    if not fits:
        raise AppError(422, "dashboards.chart_shape", path=path)


def _checked(
    db: Session, employee: EmployeePrincipal, charts: list[tuple[Chart, str]]
) -> tuple[list[int], list[str]]:
    """The forms the charts (each with its path) read and the keys of their
    other sources, once the caller can see them all and each query can run. Writes down what they were built on
    (data_sources). No commit."""
    found: dict[int, tuple[Any, Fields]] = {}
    opened: dict[str, others.Opened] = {}
    for chart, path in charts:
        if chart.query.source.type != "form":
            key = others.key_of(chart.query.source.model_dump())
            if key not in opened:
                try:
                    opened[key] = others.open_source(db, employee, chart.query.source)
                except AppError:
                    raise AppError(422, "dashboards.source_unavailable", path=f"{path}.query.source") from None
            plan = plan_of(db, chart.query, employee.organisation_id, path=f"{path}.query")
            other_rows.compile_rows(plan, opened[key].rows, path=f"{path}.query")
            _ensure_shape(chart, opened[key].fields, path)
            continue
        form_id = chart.query.source.form_id
        if form_id not in found:
            try:
                found[form_id] = _source(db, employee, form_id)[:2]
            except AppError:
                # the same for a form that is gone, hidden or another organisation's
                raise AppError(422, "dashboards.form_unavailable", path=f"{path}.query.source.form_id") from None
        form, fields = found[form_id]
        # compiling it checks it, so what is saved is what can run
        plan = plan_of(db, chart.query, employee.organisation_id, path=f"{path}.query")
        compiler.compile_query(plan, fields, _scope(form, None), path=f"{path}.query")
        _ensure_shape(chart, fields, path)
    form_ids = sorted(found)
    for form_id in form_ids:
        repository.save_source(db, employee.organisation_id, form_id, sources.snapshot_of(*found[form_id]))
    for key, other in sorted(opened.items()):
        before = repository.snapshot_at(db, employee.organisation_id, key) or {"fields": []}
        # those that went stay, for what they were called (_lost)
        fields = {f["key"]: f for f in before["fields"]}
        fields |= {f.name: {"key": f.name, "type": f.type, "label": f.label} for f in other.fields.values()}
        repository.save_other_source(
            db, employee.organisation_id, other.source.type, key, {"fields": list(fields.values())},
        )
    return form_ids, sorted(opened)


def _checked_dashboard(
    db: Session, employee: EmployeePrincipal, definition: DashboardDocument
) -> tuple[list[int], list[str]]:
    for i, f in enumerate(definition.filters):
        # one on a question no widget has now may stay: it applies to nothing
        known = f.dimension in sources.SHARED_DIMENSIONS or f.dimension in others.DIMENSIONS
        if not known and not f.dimension.startswith((sources.ANSWERS, others.COLUMNS)):
            raise AppError(422, "dashboards.unknown_field", path=f"definition.filters[{i}].dimension")
    return _checked(db, employee, [
        (w.chart, f"definition.widgets[{i}].chart") for i, w in enumerate(definition.widgets)
    ])


# --- dashboards --------------------------------------------------------------------


def _source_of(widget: dict[str, Any]) -> dict[str, Any]:
    return widget["chart"]["query"]["source"]


def locked_widget(widget: dict[str, Any]) -> dict[str, Any]:
    return {**{k: widget[k] for k in ("id", "x", "y", "w", "h")}, "locked": True}


def _hides(row: Dashboard, visible: _Visible) -> bool:
    return not all(_sees(visible, _source_of(w)) for w in row.definition["widgets"])


def get_opened(
    db: Session, dashboard_id: int, employee: EmployeePrincipal, *, lock: bool = False
) -> tuple[Dashboard, _Visible]:
    """The dashboard, and which of its sources the caller can see.
    With `lock`, held until the transaction ends."""
    row = repository.get_dashboard(db, dashboard_id, employee.organisation_id, lock=lock)
    if row is not None:
        visible = _visible(db, employee, [row])
        if _opens(row, visible, employee):
            return row, visible
    raise AppError(404, "dashboards.not_found")


def _shown(
    db: Session, row: Dashboard, visible: _Visible, employee: EmployeePrincipal
) -> dict[str, Any]:
    """The document as the caller may see it."""
    if visible.forms is None and not _hides(row, visible):
        return row.definition
    widgets, filters = row.definition["widgets"], row.definition["filters"]
    if any(f["dimension"].startswith((sources.ANSWERS, others.COLUMNS)) for f in filters):
        # a filter on a question or column may name it, so they must see a
        # widget whose source has it
        known = {*sources.SHARED_DIMENSIONS, *others.DIMENSIONS}
        seen = {others.key_of(s): s for s in map(_source_of, widgets) if _sees(visible, s)}
        for _, source in sorted(seen.items()):
            if source["type"] == "form":
                form = forms_repository.get_form(db, source["form_id"])
                known |= set(sources.fields_of(form, {})) if form is not None else set()
            else:
                known |= set(others.open_source(db, employee, _typed_source(source)).fields)
        filters = [f for f in filters if f["dimension"] in known]
    if _hides(row, visible):
        # a label may be a hidden form's question: copies of a form share keys
        filters = [{**f, "label": ""} for f in filters]
    return {
        **row.definition, "filters": filters,
        "widgets": [w if _sees(visible, _source_of(w)) else locked_widget(w) for w in widgets],
    }


def _typed_source(source: dict[str, Any]) -> Any:
    kind = source["type"]
    return others.source_of(kind, next(v for k, v in source.items() if k != "type"))


def _etag(row: Dashboard, shown: dict[str, Any]) -> str:
    # of what the caller sees: one of the whole could confirm a guess of the rest
    return fingerprint({"name": row.name, "description": row.description, "definition": shown})


def allowed(row: Dashboard, visible: _Visible, employee: EmployeePrincipal) -> dict[str, bool]:
    """Nobody changes or deletes what is hidden from them, except that whoever
    made the dashboard may delete it: its forms may be gone. One that is shared
    is its maker's to delete and to share on; those it is shared with edit it
    only if that was said. The dashboards permissions are needed all the same."""
    whole, mine = not _hides(row, visible), visible.everything or row.created_by == employee.id
    open_to_data = row.visibility == "data"
    return {
        "can_edit": whole and (mine or open_to_data or visible.shared.get(row.id, False))
        and _holds(employee, "update"),
        "can_delete": ((whole and (mine or open_to_data)) or row.created_by == employee.id)
        and _holds(employee, "delete"),
        "can_share": mine and _holds(employee, "update"),
    }


def _read(db: Session, row: Dashboard, visible: _Visible, employee: EmployeePrincipal) -> DashboardRead:
    shown = _shown(db, row, visible, employee)
    return DashboardRead(
        id=row.id, name=row.name, description=row.description, definition=shown, etag=_etag(row, shown),
        updated_at=row.updated_at, visibility=row.visibility, can_export=DashboardsEnv.DASHBOARD_FILES,
        **allowed(row, visible, employee),
    )


def read_only(db: Session, row: Dashboard, employee: EmployeePrincipal) -> DashboardRead:
    """For whoever holds a link to it (links.py): what they may see of it, and
    nothing to do with it. A file is asked for by who opens it without one."""
    read = _read(db, row, _visible(db, employee, [row]), employee)
    return read.model_copy(update=dict.fromkeys(("can_edit", "can_delete", "can_share", "can_export"), False))


def may_share(db: Session, row: Dashboard, employee: EmployeePrincipal) -> bool:
    visible = _visible(db, employee, [row])
    return _opens(row, visible, employee) and allowed(row, visible, employee)["can_share"]


def may_open(db: Session, row: Dashboard, employee: Optional[EmployeePrincipal]) -> bool:
    """Without a link; None is somebody who couldn't sign in."""
    if employee is None or not _holds(employee, "read"):
        return False
    return _opens(row, _visible(db, employee, [row]), employee)


def list_dashboards(
    db: Session, employee: EmployeePrincipal, *, q: Optional[str], limit: int, offset: int
) -> Page[DashboardSummary]:
    rows, total = repository.list_dashboards(
        db, employee.organisation_id, employee_id=employee.id, everything=_sees_every_form(employee), q=q,
        keys=others.visible_keys(db, employee), is_admin=employee.is_admin, role_id=employee.role_id,
        unit_id=employee.unit_id, limit=limit, offset=offset,
    )
    visible = _visible(db, employee, rows)
    items = [
        DashboardSummary(
            id=row.id, name=row.name, description=row.description, updated_at=row.updated_at,
            widget_count=sum(_sees(visible, _source_of(w)) for w in row.definition["widgets"]),
            created_by_me=row.created_by == employee.id, visibility=row.visibility,
            shared_with_me=row.id in visible.shared, **allowed(row, visible, employee),
        )
        for row in rows
    ]
    return Page(items=items, total=total, limit=limit, offset=offset)


def get_dashboard(db: Session, dashboard_id: int, employee: EmployeePrincipal) -> DashboardRead:
    row, visible = get_opened(db, dashboard_id, employee)
    return _read(db, row, visible, employee)


def _openable(db: Session, rows: list[Dashboard], employee: EmployeePrincipal) -> list[Dashboard]:
    """Without those that are private to somebody else, whose names say something too."""
    visible = _visible(db, employee, rows)
    return [row for row in rows if _opens(row, visible, employee)]


def broken_by_form(db: Session, form_id: int, employee: EmployeePrincipal) -> list[tuple[int, str]]:
    """The (id, name) of the dashboards with a chart that can't be drawn from
    the form as it is published now: a question it reads is gone, or is of
    another type. None unless the caller may open dashboards and see the form,
    and only those they may open."""
    if not _holds(employee, "read"):
        return []
    try:
        form, fields, _, _ = _source(db, employee, form_id)
    except AppError:
        return []

    def fails(widget: dict[str, Any]) -> bool:
        chart = Chart.model_validate(widget["chart"])
        try:
            compiler.compile_query(plan_of(db, chart.query, employee.organisation_id), fields, _scope(form, None))
            _ensure_shape(chart, fields, "chart")
        except AppError:
            return True
        return False

    return [
        (row.id, row.name)
        for row in _openable(db, repository.dashboards_on_form(db, employee.organisation_id, form_id), employee)
        if any(_source_of(w) == {"type": "form", "form_id": form_id} and fails(w) for w in row.definition["widgets"])
    ]


# --- charts whose source changed (T4.6.7) ------------------------------------------


def _asked(rule: Any) -> Iterable[str]:
    """The fields a rule names."""
    if isinstance(rule, list):
        for part in rule:
            yield from _asked(part)
    elif isinstance(rule, dict):
        for op, args in rule.items():
            if op == "var":
                yield from (a for a in (args if isinstance(args, list) else [args])[:1] if isinstance(a, str))
            else:
                yield from _asked(args)


def _wanted(plan: Plan) -> list[str]:
    wanted = [d.field for d in plan.dimensions] + [m.field for m in plan.measures if m.field]
    conditions = [plan.filters, *(m.filters for m in plan.measures)]
    return list(dict.fromkeys([*wanted, *(name for rule in conditions for name in _asked(rule))]))


def _lost(
    db: Session, query: Plan, fields: Fields, organisation_id: int, found_gone: frozenset[str] = frozenset()
) -> list[LostField]:
    gone = [name for name in _wanted(query) if name not in fields or name in found_gone]
    if not gone or query.source.type == "form":
        return [LostField(field=name, label="") for name in gone]
    before = repository.snapshot_at(db, organisation_id, others.key_of(query.source.model_dump()))
    called = {f["key"]: f["label"] for f in (before or {"fields": []})["fields"]}
    return [LostField(field=name, label=called.get(name, "")) for name in gone]


def _broken(
    db: Session, dashboards: Iterable[Dashboard], employee: EmployeePrincipal, *, key: Optional[str] = None
) -> BrokenWidgets:
    """The charts on them, of sources the caller can see, that can't be drawn
    any more; with `key`, only that source's."""
    known: dict[str, Any] = {}
    out: list[BrokenWidget] = []
    for row in dashboards:
        for widget in row.definition["widgets"]:
            source = _source_of(widget)
            its_key = others.key_of(source)
            if key is not None and its_key != key:
                continue
            if its_key not in known:
                try:
                    known[its_key] = (
                        _source(db, employee, source["form_id"]) if source["type"] == "form"
                        else others.open_source(db, employee, _typed_source(source))
                    )
                except AppError:
                    known[its_key] = None  # gone, or not theirs to see: the widget says so itself
            opened = known[its_key]
            if opened is None:
                continue
            chart = Chart.model_validate(widget["chart"])
            if isinstance(opened, others.Opened):
                name, fields, found_gone = opened.name, opened.fields, opened.lost
            else:
                name, fields, found_gone = opened[0].name, opened[1], frozenset()
            broken, missing = bool(fields) and found_gone == set(fields), []
            try:
                plan = plan_of(db, chart.query, employee.organisation_id)
                missing = _lost(db, plan, fields, employee.organisation_id, found_gone)
                broken = broken or bool(found_gone & set(_wanted(plan)))
                if isinstance(opened, others.Opened):
                    other_rows.compile_rows(plan, opened.rows)
                else:
                    compiler.compile_query(plan, fields, _scope(opened[0], None))
                _ensure_shape(chart, fields, "chart")
            except AppError:
                broken = True
            if broken:
                out.append(BrokenWidget(
                    dashboard_id=row.id, dashboard=row.name, widget_id=widget["id"], title=chart.title,
                    source_name=name, missing=missing,
                ))
    return BrokenWidgets(items=out)


def broken_widgets(db: Session, dashboard_id: int, employee: EmployeePrincipal) -> BrokenWidgets:
    row, _ = get_opened(db, dashboard_id, employee)
    return _broken(db, [row], employee)


def broken_by_source(db: Session, kind: str, source_id: int, employee: EmployeePrincipal) -> BrokenWidgets:
    source = others.source_of(kind, source_id)
    others.open_source(db, employee, source)  # a 404 unless the caller sees it
    key = others.key_of(source.model_dump())
    rows = _openable(db, repository.dashboards_on_source(db, employee.organisation_id, key), employee)
    return _broken(db, rows, employee, key=key)


def _log_data(row: Dashboard) -> dict[str, Any]:
    # nothing of the charts: they hold question texts and answers
    return {"title": row.name, "widgets": len(row.definition["widgets"])}


def _commit(db: Session, row: Dashboard, employee: EmployeePrincipal) -> DashboardRead:
    """Read back while the lock is held, so the etag is this save's."""
    db.flush()
    db.refresh(row)
    saved = _read(db, row, _visible(db, employee, [row]), employee)
    db.commit()
    return saved


def create_dashboard(db: Session, payload: DashboardCreate, employee: EmployeePrincipal) -> DashboardRead:
    form_ids, source_keys = _checked_dashboard(db, employee, payload.definition)
    row = repository.add(db, Dashboard(
        organisation_id=employee.organisation_id, name=payload.name, description=payload.description or None,
        definition=payload.definition.to_json(), form_ids=form_ids, source_keys=source_keys, created_by=employee.id,
        visibility=payload.visibility,
    ))
    audit.record_created(db, row, data=_log_data(row))
    return _commit(db, row, employee)


def update_dashboard(
    db: Session, dashboard_id: int, payload: DashboardUpdate, employee: EmployeePrincipal, *, if_match: Optional[str]
) -> DashboardRead:
    row, visible = get_opened(db, dashboard_id, employee, lock=True)
    if not allowed(row, visible, employee)["can_edit"]:
        raise AppError(403, "dashboards.hidden_widgets")
    wanted = wanted_by(if_match)
    if wanted is None:
        raise AppError(status.HTTP_428_PRECONDITION_REQUIRED, "dashboards.if_match_required")
    if wanted != _etag(row, _shown(db, row, visible, employee)):
        raise AppError(409, "dashboards.changed")
    sent = payload.model_fields_set
    stored = (row.description, row.definition)
    before = audit.snapshot(row)
    if "definition" in sent:
        row.form_ids, row.source_keys = _checked_dashboard(db, employee, payload.definition)
        row.definition = payload.definition.to_json()
    if "name" in sent:
        row.name = payload.name
    if "description" in sent:
        row.description = payload.description or None
    data = _log_data(row)
    if audit.record_changes(db, row, before, data=data) is None and (row.description, row.definition) != stored:
        audit.record(db, "dashboard.updated", entity=row, data=data)
    return _commit(db, row, employee)


def delete_dashboard(db: Session, dashboard_id: int, employee: EmployeePrincipal) -> None:
    row, visible = get_opened(db, dashboard_id, employee, lock=True)
    if not allowed(row, visible, employee)["can_delete"]:
        raise AppError(403, "dashboards.hidden_widgets")
    audit.record_deleted(db, row, data=_log_data(row))
    repository.delete(db, row)
    db.commit()


# --- saved queries -----------------------------------------------------------------


def _may_delete(row: SavedQuery, employee: EmployeePrincipal) -> bool:
    return _holds(employee, "delete") or (row.created_by == employee.id and _holds(employee, "update"))


def _read_query(row: SavedQuery, employee: EmployeePrincipal) -> SavedQueryRead:
    return SavedQueryRead(
        id=row.id, name=row.name, form_id=row.form_id, definition=row.definition,
        created_by_me=row.created_by == employee.id, can_delete=_may_delete(row, employee),
    )


def list_queries(
    db: Session, employee: EmployeePrincipal, *, form_id: Optional[int], source_key: Optional[str] = None
) -> SavedQueryList:
    rows = repository.list_queries(
        db, employee.organisation_id, employee_id=employee.id, everything=_sees_every_form(employee), form_id=form_id,
        keys=others.visible_keys(db, employee), source_key=source_key,
    )
    return SavedQueryList(items=[_read_query(row, employee) for row in rows])


def create_query(db: Session, payload: SavedQueryCreate, employee: EmployeePrincipal) -> SavedQueryRead:
    form_ids, keys = _checked(db, employee, [(payload.definition, "definition")])
    row = repository.add(db, SavedQuery(
        organisation_id=employee.organisation_id, name=payload.name, form_id=next(iter(form_ids), None),
        source_key=next(iter(keys), None),
        definition=payload.definition.to_json(), created_by=employee.id,
    ))
    audit.record_created(db, row)
    saved = _read_query(row, employee)
    db.commit()
    return saved


def sees_source(db: Session, row: SavedQuery | MeasureRow, employee: EmployeePrincipal) -> bool:
    """Of what is kept on one source."""
    if row.form_id is None:
        return row.source_key in others.visible_keys(db, employee)
    forms = _visible_forms(db, employee, [row.form_id])
    return forms is None or row.form_id in forms


def delete_query(db: Session, query_id: int, employee: EmployeePrincipal) -> None:
    row = repository.get_query(db, query_id, employee.organisation_id)
    mine = row is not None and row.created_by == employee.id
    if row is None or not (mine or sees_source(db, row, employee)):
        raise AppError(404, "dashboards.query_not_found")
    if not _may_delete(row, employee):
        raise AppError(403, "dashboards.query_delete_denied")
    audit.record_deleted(db, row)
    repository.delete(db, row)
    db.commit()
