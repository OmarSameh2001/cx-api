"""Dashboards on form responses (E3.8): who may see them, what they hold, and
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
"""

import hashlib
import json
from datetime import date, datetime, time, timedelta
from typing import Any, Iterable, Optional, Sequence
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
from modules.employees import repository as employees_repository
from modules.forms import access as form_access
from modules.forms import behaviour
from modules.forms import repository as forms_repository
from modules.forms.dto import is_scored
from modules.forms.logic import OTHER
from modules.forms.service import lookup_labeller, published
from modules.results import repository as results_repository
from modules.results import service as results
from modules.results.dto import ResultsFilters
from modules.schemas.dto import Chart, Dashboard as DashboardDocument, Query
from modules.units import repository as units_repository

from . import compiler, ready_made, repository, sources
from .dto import (
    DashboardCreate, DashboardRead, DashboardSummary, DashboardUpdate, FilterValue, QueryResult, QueryRun, ReadyMade,
    ResultColumn, SavedQueryCreate, SavedQueryList, SavedQueryRead, SourceField, SourceList, SourceRead, SourceRef,
)
from .model import Dashboard, SavedQuery

# what Postgres answers when a statement runs into its timeout
QUERY_CANCELED = "57014"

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


def _sees(visible: Optional[set[int]], form_id: int) -> bool:
    return visible is None or form_id in visible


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
    return SourceList(items=[SourceRef(form_id=form_id, name=name) for form_id, name in rows])


def get_source(db: Session, form_id: int, employee: EmployeePrincipal, *, locale: str) -> SourceRead:
    form, fields, _, _ = _source(db, employee, form_id, locale)
    return SourceRead(form_id=form.id, name=form.name, fields=[
        SourceField(
            field=f.name, label=f.label, type=f.type, dimension=f.dimension, measure=f.measure, multiple=f.multiple,
            options=f.options, question_type=f.question_type,
        )
        for f in fields.values()
    ])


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
    rows = _rows(db, compiler.compile_query(query, fields, _scope(form, units)))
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
    rows = _rows(db, compiler.compile_query(query, fields, _scope(form, units)))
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
    )
    return ReadyMade(form_id=form.id, name=form.name, definition=definition.to_json())


# --- running a query ---------------------------------------------------------------


def _scope(form, units: Optional[set[int]], timezone: str = "UTC") -> compiler.Scope:
    return compiler.Scope(
        organisation_id=form.organisation_id, form_id=form.id, unit_ids=None if units is None else sorted(units),
        attempt_policy=results.policy_of(form), timezone=timezone,
    )


def query_key(
    *, organisation_id: int, unit_ids: Optional[Iterable[int]], form_id: int, form_version_id: Optional[int],
    attempt_policy: str, anonymous: bool, timezone: str, query: Query, filters: Sequence[FilterValue] = (),
) -> str:
    """The same for the same rows (T3.8.5), for T4.7.6 to cache them by.
    `unit_ids`: the units the rows are limited to in the end, None for no
    limit; two callers with different units never share a key. `anonymous`:
    whether the form is now, which decides the units shown."""
    asked = [
        {**f.model_dump(mode="json"), "values": sorted(map(json.dumps, f.values)) if f.values else None}
        for f in filters
    ]
    state = {
        "organisation": organisation_id, "units": "all" if unit_ids is None else sorted(unit_ids), "form": form_id,
        "version": form_version_id, "attempts": attempt_policy, "anonymous": anonymous, "timezone": timezone,
        "query": query.to_json(),
        "filters": sorted(json.dumps(f, sort_keys=True) for f in asked),
    }
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode("utf-8")).hexdigest()


def _between(wanted: FilterValue, timezone: str) -> list[Any]:
    """Both days included, as the organisation's calendar has them."""
    def start_of(day: date) -> datetime:
        return datetime.combine(day, time.min, ZoneInfo(timezone))

    return results_repository.submission_conditions(
        submitted_from=start_of(wanted.from_) if wanted.from_ else None,
        submitted_to=start_of(wanted.to + timedelta(days=1)) if wanted.to else None,
    )


def run_query(db: Session, payload: QueryRun, employee: EmployeePrincipal, *, locale: str) -> QueryResult:
    query, organisation_id = payload.query, employee.organisation_id
    form, fields, units, scope = _source(db, employee, query.source.form_id, locale)
    timezone = calendars.for_organisation(db, organisation_id).timezone

    applied: list[str] = []
    conditions: list[Any] = []
    filters: list[tuple[sources.SourceField, list[Any]]] = []
    within = units  # what a unit filter leaves of them
    for i, wanted in enumerate(payload.filters):
        f = fields.get(wanted.dimension)
        if f is None or not f.dimension:
            continue  # this form doesn't have it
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

    statement = compiler.compile_query(
        query, fields, _scope(form, units, timezone), filters=filters, conditions=conditions,
    )
    # no unit left: no rows, without asking
    rows = [] if within is not None and not within else _rows(db, statement)
    return _result(
        db, query, fields, rows[:query.limit], organisation_id=organisation_id, locale=locale,
        truncated=len(rows) > query.limit, scope=scope, timezone=timezone, applied_filters=applied,
    )


def _rows(db: Session, statement) -> list[dict[str, Any]]:
    try:
        return repository.run_chart(db, statement, timeout_ms=DashboardsEnv.DASHBOARD_QUERY_TIMEOUT_MS)
    except DBAPIError as exc:
        # nothing more can run in the transaction it failed in
        db.rollback()
        if getattr(exc.orig, "pgcode", None) == QUERY_CANCELED:
            raise AppError(status.HTTP_504_GATEWAY_TIMEOUT, "dashboards.query_timeout") from None
        raise


def _json(value: Any) -> Any:
    return value.isoformat() if isinstance(value, date) else value


def _result(
    db: Session, query: Query, fields: Fields, rows: list[dict[str, Any]], *, organisation_id: int, locale: str,
    **said: Any,
) -> QueryResult:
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
            names = (employees_repository if people else units_repository).names_in_organisation(
                db, found, organisation_id
            )
            labels[d.field] = {str(id_): name for id_, name in names.items()}
        columns.append(ResultColumn(
            key=d.field, kind="dimension", type=f.type, label=d.label or f.label, options=options,
            bucket=(d.bucket or "day") if f.type == "date" else None,
        ))
    for i, m in enumerate(query.measures):
        keys[f"m{i}"] = m.name
        columns.append(ResultColumn(
            key=m.name, kind="measure", type="number", bucket=None, options=None,
            label=m.label or (fields[m.field].label if m.field else ""),
        ))
    return QueryResult(
        columns=columns, labels=labels, **said,
        rows=[{key: _json(row[name]) for name, key in keys.items()} for row in rows],
    )


# --- checking a chart before it is saved -------------------------------------------


def _ensure_shape(chart: Chart, fields: Fields, path: str) -> None:
    """That a chart of this type can draw the query's rows."""
    dimensions, measures = chart.query.dimensions, chart.query.measures
    first = fields[dimensions[0].field] if dimensions else None
    if chart.type == "kpi":
        fits = not dimensions and len(measures) == 1
    elif chart.type == "pie":
        fits = len(dimensions) == 1 and len(measures) == 1 and not first.multiple
    elif chart.type == "table":
        fits = True
    else:  # bar and line; a second dimension is the series
        fits = len(dimensions) == 1 or (len(dimensions) == 2 and len(measures) == 1)
        fits = fits and (chart.type == "bar" or first.type == "date")
    if not fits:
        raise AppError(422, "dashboards.chart_shape", path=path)


def _checked(db: Session, employee: EmployeePrincipal, charts: list[tuple[Chart, str]]) -> list[int]:
    """The forms the charts (each with its path) read, once the caller can see
    every form and each query can run. Writes down what they were built on
    (data_sources). No commit."""
    found: dict[int, tuple[Any, Fields]] = {}
    for chart, path in charts:
        form_id = chart.query.source.form_id
        if form_id not in found:
            try:
                found[form_id] = _source(db, employee, form_id)[:2]
            except AppError:
                # the same for a form that is gone, hidden or another organisation's
                raise AppError(422, "dashboards.form_unavailable", path=f"{path}.query.source.form_id") from None
        form, fields = found[form_id]
        # compiling it checks it, so what is saved is what can run
        compiler.compile_query(chart.query, fields, _scope(form, None), path=f"{path}.query")
        _ensure_shape(chart, fields, path)
    form_ids = sorted(found)
    for form_id in form_ids:
        repository.save_source(db, employee.organisation_id, form_id, sources.snapshot_of(*found[form_id]))
    return form_ids


def _checked_dashboard(db: Session, employee: EmployeePrincipal, definition: DashboardDocument) -> list[int]:
    for i, f in enumerate(definition.filters):
        # one on a question no widget has now may stay: it applies to nothing
        if f.dimension not in sources.SHARED_DIMENSIONS and not f.dimension.startswith(sources.ANSWERS):
            raise AppError(422, "dashboards.unknown_field", path=f"definition.filters[{i}].dimension")
    return _checked(db, employee, [
        (w.chart, f"definition.widgets[{i}].chart") for i, w in enumerate(definition.widgets)
    ])


# --- dashboards --------------------------------------------------------------------


def _form_of(widget: dict[str, Any]) -> int:
    return widget["chart"]["query"]["source"]["form_id"]


def _locked_widget(widget: dict[str, Any]) -> dict[str, Any]:
    return {**{k: widget[k] for k in ("id", "x", "y", "w", "h")}, "locked": True}


def _hides(row: Dashboard, visible: Optional[set[int]]) -> bool:
    return not all(_sees(visible, _form_of(w)) for w in row.definition["widgets"])


def _get(
    db: Session, dashboard_id: int, employee: EmployeePrincipal, *, lock: bool = False
) -> tuple[Dashboard, Optional[set[int]]]:
    """The dashboard, and which of its forms the caller can see (None: all).
    With `lock`, held until the transaction ends."""
    row = repository.get_dashboard(db, dashboard_id, employee.organisation_id, lock=lock)
    if row is not None:
        visible = _visible_forms(db, employee, row.form_ids)
        if visible is None or visible or row.created_by == employee.id:
            return row, visible
    raise AppError(404, "dashboards.not_found")


def _shown(db: Session, row: Dashboard, visible: Optional[set[int]]) -> dict[str, Any]:
    """The document as the caller may see it."""
    if visible is None:
        return row.definition
    widgets, filters = row.definition["widgets"], row.definition["filters"]
    if any(f["dimension"].startswith(sources.ANSWERS) for f in filters):
        # a filter on a question may name it, so they must see a widget whose
        # form has it
        known = set(sources.SHARED_DIMENSIONS)
        for form_id in sorted({_form_of(w) for w in widgets} & visible):
            form = forms_repository.get_form(db, form_id)
            known |= set(sources.fields_of(form, {})) if form is not None else set()
        filters = [f for f in filters if f["dimension"] in known]
    if _hides(row, visible):
        # a label may be a hidden form's question: copies of a form share keys
        filters = [{**f, "label": ""} for f in filters]
    return {
        **row.definition, "filters": filters,
        "widgets": [w if _sees(visible, _form_of(w)) else _locked_widget(w) for w in widgets],
    }


def _etag(row: Dashboard, shown: dict[str, Any]) -> str:
    # of what the caller sees: one of the whole could confirm a guess of the rest
    return fingerprint({"name": row.name, "description": row.description, "definition": shown})


def _allowed(row: Dashboard, visible: Optional[set[int]], employee: EmployeePrincipal) -> dict[str, bool]:
    """Nobody changes or deletes what is hidden from them, except that whoever
    made the dashboard may delete it: its forms may be gone."""
    whole = not _hides(row, visible)
    return {
        "can_edit": whole and _holds(employee, "update"),
        "can_delete": (whole or row.created_by == employee.id) and _holds(employee, "delete"),
    }


def _read(db: Session, row: Dashboard, visible: Optional[set[int]], employee: EmployeePrincipal) -> DashboardRead:
    shown = _shown(db, row, visible)
    return DashboardRead(
        id=row.id, name=row.name, description=row.description, definition=shown, etag=_etag(row, shown),
        updated_at=row.updated_at, **_allowed(row, visible, employee),
    )


def list_dashboards(
    db: Session, employee: EmployeePrincipal, *, q: Optional[str], limit: int, offset: int
) -> Page[DashboardSummary]:
    rows, total = repository.list_dashboards(
        db, employee.organisation_id, employee_id=employee.id, everything=_sees_every_form(employee), q=q,
        limit=limit, offset=offset,
    )
    visible = _visible_forms(db, employee, [form_id for row in rows for form_id in row.form_ids])
    items = [
        DashboardSummary(
            id=row.id, name=row.name, description=row.description, updated_at=row.updated_at,
            widget_count=sum(_sees(visible, _form_of(w)) for w in row.definition["widgets"]),
            created_by_me=row.created_by == employee.id, **_allowed(row, visible, employee),
        )
        for row in rows
    ]
    return Page(items=items, total=total, limit=limit, offset=offset)


def get_dashboard(db: Session, dashboard_id: int, employee: EmployeePrincipal) -> DashboardRead:
    row, visible = _get(db, dashboard_id, employee)
    return _read(db, row, visible, employee)


def broken_by_form(db: Session, form_id: int, employee: EmployeePrincipal) -> list[tuple[int, str]]:
    """The (id, name) of the dashboards with a chart that can't be drawn from
    the form as it is published now: a question it reads is gone, or is of
    another type. None unless the caller may open dashboards and see the form."""
    if not _holds(employee, "read"):
        return []
    try:
        form, fields, _, _ = _source(db, employee, form_id)
    except AppError:
        return []

    def fails(widget: dict[str, Any]) -> bool:
        chart = Chart.model_validate(widget["chart"])
        try:
            compiler.compile_query(chart.query, fields, _scope(form, None))
            _ensure_shape(chart, fields, "chart")
        except AppError:
            return True
        return False

    return [
        (row.id, row.name) for row in repository.dashboards_on_form(db, employee.organisation_id, form_id)
        if any(_form_of(w) == form_id and fails(w) for w in row.definition["widgets"])
    ]


def _log_data(row: Dashboard) -> dict[str, Any]:
    # nothing of the charts: they hold question texts and answers
    return {"title": row.name, "widgets": len(row.definition["widgets"])}


def _commit(db: Session, row: Dashboard, employee: EmployeePrincipal) -> DashboardRead:
    """Read back while the lock is held, so the etag is this save's."""
    db.flush()
    db.refresh(row)
    saved = _read(db, row, _visible_forms(db, employee, row.form_ids), employee)
    db.commit()
    return saved


def create_dashboard(db: Session, payload: DashboardCreate, employee: EmployeePrincipal) -> DashboardRead:
    form_ids = _checked_dashboard(db, employee, payload.definition)
    row = repository.add(db, Dashboard(
        organisation_id=employee.organisation_id, name=payload.name, description=payload.description or None,
        definition=payload.definition.to_json(), form_ids=form_ids, created_by=employee.id,
    ))
    audit.record_created(db, row, data=_log_data(row))
    return _commit(db, row, employee)


def update_dashboard(
    db: Session, dashboard_id: int, payload: DashboardUpdate, employee: EmployeePrincipal, *, if_match: Optional[str]
) -> DashboardRead:
    row, visible = _get(db, dashboard_id, employee, lock=True)
    if not _allowed(row, visible, employee)["can_edit"]:
        raise AppError(403, "dashboards.hidden_widgets")
    wanted = wanted_by(if_match)
    if wanted is None:
        raise AppError(status.HTTP_428_PRECONDITION_REQUIRED, "dashboards.if_match_required")
    if wanted != _etag(row, _shown(db, row, visible)):
        raise AppError(409, "dashboards.changed")
    sent = payload.model_fields_set
    stored = (row.description, row.definition)
    before = audit.snapshot(row)
    if "definition" in sent:
        row.form_ids = _checked_dashboard(db, employee, payload.definition)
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
    row, visible = _get(db, dashboard_id, employee, lock=True)
    if not _allowed(row, visible, employee)["can_delete"]:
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


def list_queries(db: Session, employee: EmployeePrincipal, *, form_id: Optional[int]) -> SavedQueryList:
    rows = repository.list_queries(
        db, employee.organisation_id, employee_id=employee.id, everything=_sees_every_form(employee), form_id=form_id,
    )
    return SavedQueryList(items=[_read_query(row, employee) for row in rows])


def create_query(db: Session, payload: SavedQueryCreate, employee: EmployeePrincipal) -> SavedQueryRead:
    [form_id] = _checked(db, employee, [(payload.definition, "definition")])
    row = repository.add(db, SavedQuery(
        organisation_id=employee.organisation_id, name=payload.name, form_id=form_id,
        definition=payload.definition.to_json(), created_by=employee.id,
    ))
    audit.record_created(db, row)
    saved = _read_query(row, employee)
    db.commit()
    return saved


def delete_query(db: Session, query_id: int, employee: EmployeePrincipal) -> None:
    row = repository.get_query(db, query_id, employee.organisation_id)
    mine = row is not None and row.created_by == employee.id
    if row is None or not (mine or _sees(_visible_forms(db, employee, [row.form_id]), row.form_id)):
        raise AppError(404, "dashboards.query_not_found")
    if not _may_delete(row, employee):
        raise AppError(403, "dashboards.query_delete_denied")
    audit.record_deleted(db, row)
    repository.delete(db, row)
    db.commit()
