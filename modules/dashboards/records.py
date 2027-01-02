"""What is behind a chart, or one mark of it (T4.7.4): the responses of a form,
or the runs of a workflow.

Two rules one after the other. The chart's own: only what it counts for this
person is looked for. Then the list's (submissions, workflow runs): it decides
which of those they may open, in which order, and what it tells of each. So
nothing is listed here that they couldn't find there.
"""

from typing import Any

from sqlalchemy.orm import Session

from common.errors import AppError
from modules.auth.dto import EmployeePrincipal
from modules.results.repository import FINISHED
from modules.submissions import service as submissions
from modules.workflow_instances import service as instances

from . import compiler, service
from .dto import At, Record, Records, RecordsRun

# of one mark; the latest
MOST = 5_000


def _mark(asked: service.Prepared, at: list[At]) -> dict[str, Any]:
    """The mark's value per column of the query."""
    places = {d.field: f"d{i}" for i, d in enumerate(asked.plan.dimensions)}
    found: dict[str, Any] = {}
    for i, one in enumerate(at):
        column = places.get(one.field)
        if column is None or column in found:
            raise AppError(422, "dashboards.unknown_field", path=f"at[{i}].field")
        value = one.value
        if value is not None:
            f = asked.fields.get(one.field)
            if f is None:
                raise AppError(422, "dashboards.unknown_field", path=f"at[{i}].field")
            value = compiler.literal(f, value, f"at[{i}].value")
        found[column] = value
    return found


def _responses(db: Session, form_id: int, ids: list[int], payload: RecordsRun, employee: EmployeePrincipal):
    rows, total = submissions.list_submissions(
        db, principal=employee, form_id=form_id, mine_only=False, status_in=list(FINISHED), submitter_search=None,
        sort_by="submitted_at", sort_dir="desc", limit=payload.limit, offset=payload.offset, only_ids=ids,
    )
    items = []
    for row in rows:
        read = submissions.serialize_read(row, principal=employee)
        items.append(Record(
            id=read.id, name=read.form_name or "", status=read.status, at=read.submitted_at or read.started_at,
            sender=read.submitter_name, anonymous=read.anonymous, score=read.score if read.scored else None,
        ))
    return items, total


def _runs(db: Session, workflow_id: int, ids: list[int], payload: RecordsRun, employee: EmployeePrincipal, locale: str):
    page = instances.list_instances(
        db, employee, locale, status=None, workflow_id=workflow_id, limit=payload.limit, offset=payload.offset,
        only_ids=ids,
    )
    return [
        Record(id=run.id, name=run.workflow_name, status=run.status, at=run.started_at, outcome=run.outcome)
        for run in page.items
    ], page.total


def run(db: Session, payload: RecordsRun, employee: EmployeePrincipal, *, locale: str) -> Records:
    source = payload.query.source
    if source.type not in ("form", "workflow", "workflow_tasks"):
        raise AppError(422, "dashboards.no_records")
    query = payload.query.model_copy(update={"limit": MOST})
    asked = service.prepare(db, query, payload.filters, employee, locale=locale)
    statement = asked.statement(_mark(asked, payload.at))
    found = [] if asked.nothing else [row["id"] for row in service.run_rows(db, statement)]
    ids, items, total = found[:MOST], [], 0
    if ids and source.type == "form":
        items, total = _responses(db, source.form_id, ids, payload, employee)
    elif ids:
        items, total = _runs(db, source.workflow_id, ids, payload, employee, locale)
    return Records(
        kind="submission" if source.type == "form" else "workflow_instance", items=items, total=total,
        limit=payload.limit, offset=payload.offset, truncated=len(found) > MOST,
    )
