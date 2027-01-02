"""Calculated measures (T4.7.1): who makes, changes and deletes them.

Whoever may chart a source sees and uses its measures; changing one changes
every chart that uses it, so that is for who made it and admins. Another
organisation's, or one of a source the caller can't see, is a 404. How one is
worked out is in calculated.py.
"""

from typing import Any, Optional

from fastapi import status
from sqlalchemy.orm import Session

from common.errors import AppError
from common.fingerprint import wanted_by
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.schemas.dto import CalculatedMeasure as Definition, Measure, Query

from . import repository, service
from .calculated import expand
from .dto import MeasureCreate, MeasureRead, MeasureUpdate
from .model import CalculatedMeasure

MOST_PER_SOURCE = 100


def _ensure_works(db: Session, definition: Definition, employee: EmployeePrincipal) -> None:
    """That the caller may chart its source, and the source can answer it."""
    query = Query(source=definition.source, measures=[Measure(name="value", agg="calculated", measure_id=1)])
    try:
        asked = service.prepare(db, query.model_copy(update={"measures": [Measure(name="value", agg="count")]}), (), employee, locale="en")
    except AppError:
        # the same for one that is gone, hidden or another organisation's
        raise AppError(422, "dashboards.measure_source", path="definition.source") from None
    try:
        asked._replace(plan=expand(query, {1: definition})).statement()
    except AppError as exc:
        raise AppError(exc.status_code, exc.code, **{**exc.params, "path": "definition"}) from None


def _get(db: Session, measure_id: int, employee: EmployeePrincipal) -> CalculatedMeasure:
    row = repository.get_measure(db, measure_id, employee.organisation_id, lock=True)
    if row is not None and (row.created_by == employee.id or service.sees_source(db, row, employee)):
        return row
    raise AppError(404, "dashboards.measure_not_found")


def _changeable(db: Session, measure_id: int, employee: EmployeePrincipal) -> CalculatedMeasure:
    row = _get(db, measure_id, employee)
    if not service.may_change_measure(row, employee):
        raise AppError(403, "dashboards.measure_denied")
    return row


def _saved(db: Session, row: CalculatedMeasure, employee: EmployeePrincipal) -> MeasureRead:
    db.flush()
    db.refresh(row)
    saved = service.read_measure(row, employee)
    db.commit()
    return saved


def create(db: Session, payload: MeasureCreate, employee: EmployeePrincipal) -> MeasureRead:
    definition = payload.definition
    _ensure_works(db, definition, employee)
    of: dict[str, Any] = service.source_columns(definition.source)
    if repository.count_measures(db, employee.organisation_id, **of) >= MOST_PER_SOURCE:
        raise AppError(409, "dashboards.measures_full", limit=MOST_PER_SOURCE)
    row = repository.add(db, CalculatedMeasure(
        organisation_id=employee.organisation_id, name=payload.name, definition=definition.to_json(),
        created_by=employee.id, **of,
    ))
    audit.record_created(db, row)
    return _saved(db, row, employee)


def update(
    db: Session, measure_id: int, payload: MeasureUpdate, employee: EmployeePrincipal, *, if_match: Optional[str]
) -> MeasureRead:
    row = _changeable(db, measure_id, employee)
    wanted = wanted_by(if_match)
    if wanted is None:
        raise AppError(status.HTTP_428_PRECONDITION_REQUIRED, "dashboards.measure_if_match")
    if wanted != service.read_measure(row, employee).etag:
        raise AppError(409, "dashboards.measure_changed")
    sent, stored, before = payload.model_fields_set, row.definition, audit.snapshot(row)
    if "definition" in sent:
        if payload.definition.source.model_dump() != stored["source"]:
            raise AppError(422, "dashboards.measure_source", path="definition.source")
        _ensure_works(db, payload.definition, employee)
        row.definition = payload.definition.to_json()
    if "name" in sent:
        row.name = payload.name
    if audit.record_changes(db, row, before) is None and row.definition != stored:
        audit.record(db, "calculated_measure.updated", entity=row, data={"title": row.name})
    return _saved(db, row, employee)


def delete(db: Session, measure_id: int, employee: EmployeePrincipal, *, confirm: bool) -> None:
    row = _changeable(db, measure_id, employee)
    # how many, not which: the caller may not be allowed to open them
    used = repository.count_measure_users(db, employee.organisation_id, row.id)
    if used and not confirm:
        raise AppError(409, "dashboards.measure_in_use", count=used)
    audit.record_deleted(db, row, data={"charts_on": used})
    repository.delete(db, row)
    db.commit()
