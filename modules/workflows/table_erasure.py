"""Takes what a response wrote out of the data tables when it is anonymised or
deleted (E4.3).

- A row that a run about it made is deleted, and links to that row are
  emptied. Not once somebody else, a person or another response, has written in
  it: that is theirs, and then it is like a row it only changed.
- In a row it only changed, the columns it filled are emptied. So is, in any
  row, a column that another response's run filled with its answers: a form
  step's, or ones read from a row.
- A field another workflow gave a run with its answers is taken out.

What somebody has written over since is theirs and stays
(data_tables.repository.forget_sources).

Call it before the response is deleted, as the runs, which say what it wrote,
go with it. No commit.
"""

import time
from collections import defaultdict
from dataclasses import dataclass, field as dataclass_field
from typing import Iterable

from sqlalchemy.orm import Session

from modules.audit import service as audit
from modules.data_tables import repository as rows_repository

from . import table_repository

# longer than a step waits for a lock (workflows.repository.limit_waits)
LATE_SECONDS = 10


@dataclass
class _Plan:
    made: dict[int, set[int]] = dataclass_field(default_factory=lambda: defaultdict(set))  # table -> rows to delete
    # table -> row -> columns to empty
    emptied: dict[int, dict[int, set[str]]] = dataclass_field(default_factory=lambda: defaultdict(dict))
    linking: dict[int, dict[int, list[str]]] = dataclass_field(default_factory=dict)  # table -> who links to it

    @property
    def tables(self) -> set[int]:
        return {*self.made, *self.emptied, *(t for tables in self.linking.values() for t in tables)}


def _plan(db: Session, ids: list[int], runs: set[int], organisation_id: int) -> _Plan:
    plan = _Plan()
    found = table_repository.written_from(db, ids, organisation_id)
    theirs: dict[int, set[str]] = defaultdict(set)  # row -> the columns that hold something of theirs
    made: dict[int, set[int]] = defaultdict(set)
    for table_id, row_id, created, instance_id, column in found:
        if column is not None:
            theirs[row_id].add(column)
        if created and instance_id in runs:
            made[table_id].add(row_id)
    for table_id, row_ids in made.items():
        filled = rows_repository.filled_columns(db, table_id, organisation_id, sorted(row_ids))
        others = table_repository.written_by_others(db, sorted(row_ids), ids, organisation_id)
        if gone := {i for i in row_ids if i not in others and filled.get(i, set()) <= theirs[i]}:
            plan.made[table_id] = gone
    for table_id, row_id, _, _, column in found:
        if column is not None and row_id not in plan.made.get(table_id, ()):
            plan.emptied[table_id].setdefault(row_id, set()).add(column)
    for table_id in plan.made:
        plan.linking[table_id] = rows_repository.linking_columns(db, table_id, organisation_id)
    return plan


def _clear_fields(db: Session, ids: list[int], organisation_id: int, *, wait: bool = True) -> None:
    # again until there is none: a run that was waited for may just have
    # started another one with them
    while given := table_repository.lock_given(db, ids, organisation_id, wait=wait):
        for instance in given:
            names = table_repository.fields_given(db, instance.id, ids, organisation_id)
            instance.fields = {k: v for k, v in (instance.fields or {}).items() if k not in names}
        db.flush()
        table_repository.forget_given(db, [i.id for i in given], ids, organisation_id)


def _clear_late_fields(db: Session, ids: list[int], organisation_id: int) -> None:
    """Those of a run that was started while the table work was waited for. Its
    own step may hold it and wait for that work in turn: it isn't waited for,
    but tried again until that step gives up (limit_waits), which is retried."""
    until = time.monotonic() + LATE_SECONDS
    while True:
        _clear_fields(db, ids, organisation_id, wait=False)
        if not table_repository.is_given(db, ids, organisation_id):
            return
        if time.monotonic() > until:
            raise TimeoutError("a run that holds an erased answer stayed locked")
        time.sleep(0.1)


def _empty(db: Session, table_id: int, organisation_id: int, rows: dict[int, set[str]]) -> None:
    for row in rows_repository.rows_with(db, table_id, organisation_id, "id", sorted(rows), lock=True):
        row.data = {key: value for key, value in row.data.items() if key not in rows[row.id]}
    db.flush()


def _unlink(db: Session, table_id: int, row_ids: set[int], linking: dict[int, list[str]], organisation_id: int) -> None:
    for other_id, keys in sorted(linking.items()):
        for key in keys:
            rows = rows_repository.rows_with(db, other_id, organisation_id, key, sorted(row_ids), lock=True)
            for row in rows:
                row.data = {k: v for k, v in row.data.items() if k != key}
            db.flush()
            if rows:
                rows_repository.forget_sources(db, organisation_id, [r.id for r in rows], [key])


def erase(db: Session, *, organisation_id: int, submission_ids: Iterable[int]) -> None:
    ids = sorted(set(submission_ids))
    if not ids:
        return
    table_repository.lock_responses(db, ids, organisation_id)
    runs = table_repository.lock_runs(db, ids, organisation_id)
    _clear_fields(db, ids, organisation_id)
    if not table_repository.written_from(db, ids, organisation_id):
        return
    table_repository.hold_table_work(db, organisation_id, alone=True)
    _clear_late_fields(db, ids, organisation_id)
    # Alone, every table there is something to do in: nobody writes a row or
    # links to one meanwhile. Looked at again once they are held
    held: set[int] = set()
    while missing := (plan := _plan(db, ids, runs, organisation_id)).tables - held:
        for table_id in sorted(missing):
            rows_repository.lock_table(db, table_id, organisation_id)
        held |= missing

    for table_id, rows in sorted(plan.emptied.items()):
        _empty(db, table_id, organisation_id, rows)
    for table_id, row_ids in sorted(plan.made.items()):
        _unlink(db, table_id, row_ids, plan.linking[table_id], organisation_id)
    for table_id, row_ids in sorted(plan.made.items()):
        rows_repository.delete_rows(db, table_id, organisation_id, sorted(row_ids))
    table_repository.forget_responses(db, ids, runs, organisation_id)
    _log(db, plan, organisation_id)


def _log(db: Session, plan: _Plan, organisation_id: int) -> None:
    """How many rows, never which, nor whose."""
    for table_id in sorted({*plan.made, *plan.emptied}):
        table = rows_repository.get_table(db, table_id, organisation_id)
        audit.record(db, "data_table.rows_erased", entity=table, data={
            "title": table.name, "deleted": len(plan.made.get(table_id, ())),
            "emptied": len(plan.emptied.get(table_id, ())),
        })
