"""The actions on data tables (E4.3): a step adds, changes or finds a row.

They run without a user: whoever publishes the workflow must reach the tables
(checks.py). A value is checked like one a person writes (data_tables.values),
and nothing is converted but for a text column, which takes an answer as it
reads in a message. What doesn't fit stops the run, with the column's key only.

A step makes one row in a run, however often it comes here: retried, in a loop,
or after the response was sent back and sent again, it changes the row it made.
An upsert that now looks for another value leaves it, once others have written in it.

With each column goes which responses are in it (`behind`): the run's own,
those of form steps, and those already in a row that was read. Erasing one of
them takes out what it wrote (table_erasure.py). A response that retention has
anonymised writes nothing more.
"""

from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy.orm.attributes import flag_modified

from modules.data_tables import repository as rows_repository
from modules.data_tables import values
from modules.data_tables.model import DataTable, DataTableRow
from modules.forms import behaviour
from modules.forms import repository as forms_repository
from modules.forms.logic import NOT_APPLICABLE

from . import context, repository, table_repository
from .actions import _readable, action, as_text
from .document import FindRow, InsertRow, RowMatch, UpdateRow, UpsertRow
from .model import WorkflowTableRow
from .steps import Step, StepFailed
from .table_use import column_of

# a value as stored (None: empty), and the responses it is made of besides the run's own
Filled = tuple[Any, set[int]]
# how many column keys the audit log names
LOGGED_COLUMNS = 20


def _now() -> datetime:
    return datetime.now(timezone.utc)


def behind(step: Step, rule: Any) -> set[int]:
    """The other responses whose answers a rule reads."""
    organisation_id, found = step.instance.organisation_id, set()
    for path in context.paths(rule):
        ref = context.parse_ref(path) if path is not None else None
        if ref is None:
            continue
        if ref.root == "forms" and ref.name in step.form_submissions:
            found.add(step.form_submissions[ref.name].id)
        elif ref.root == "decisions" and path.endswith(".by"):
            # who answered a form step is who sent its response
            answered = ((step.instance.decisions or {}).get(ref.name) or {}).get("submission_id")
            found |= {answered} - {None}
        elif ref.root == "fields" and step.instance.parent_id is not None:
            found |= table_repository.in_field(step.db, step.instance.id, ref.name, organisation_id)
        elif ref.root == "rows" and ref.name in step.table_rows:
            kept = step.table_rows[ref.name]
            # by whose answer it was found, and who is in what is read
            found |= table_repository.found_by(step.db, kept.id, organisation_id)
            found |= table_repository.in_column(step.db, kept.row_id, ref.key, organisation_id)
            at = step.row_of(ref) if ref.linked is not None else None
            if at is not None:
                found |= table_repository.in_column(step.db, at[1], ref.linked, organisation_id)
    return found - {step.instance.submission_id}


# --- what a step has before it writes ---------------------------------------------------


def _failed(code: str, table: DataTable, column: str) -> StepFailed:
    return StepFailed(code, {"table_id": table.id, "column": column})


def _table(step: Step, table_id: Optional[int]) -> DataTable:
    """The table, its columns held as they are."""
    organisation_id = step.instance.organisation_id
    if table_id is None:
        raise StepFailed("table_missing")
    table_repository.hold_table_work(step.db, organisation_id)
    rows_repository.lock_table(step.db, table_id, organisation_id, shared=True)
    table = rows_repository.get_table(step.db, table_id, organisation_id)
    if table is None:
        raise StepFailed("table_missing", {"table_id": table_id})
    return table


def _column(table: DataTable, key: str) -> dict[str, Any]:
    column = column_of(table.definition, key)
    if column is None:
        raise _failed("column_missing", table, key)
    return column


def fitted(step: Step, table: DataTable, key: str, rule: Any) -> Any:
    """What a rule gives for a column, as it is stored. None: empty."""
    column = _column(table, key)
    value = _readable(step, rule, step.value(rule))
    if column["type"] == "text":
        value = as_text(value)
    if values.is_empty(value) or (column["type"] == "number" and value == NOT_APPLICABLE):  # a scale's "N/A"
        return None
    try:
        return values.stored(column["type"], value)
    except values.Invalid:
        raise _failed("row_value_invalid", table, key) from None


def _value(step: Step, table: DataTable, key: str, rule: Any) -> Filled:
    _column(table, key)
    others = behind(step, rule)
    # a field another workflow gave this one can outlive the response it came from
    if not table_repository.are_kept(step.db, others, step.instance.organisation_id):
        return None, set()
    return fitted(step, table, key, rule), others


def _filled(step: Step, table: DataTable, rules: dict[str, Any]) -> dict[str, Filled]:
    return {key: _value(step, table, key, rule) for key, rule in rules.items()}


def _sought(step: Step, table: DataTable, match: RowMatch) -> Filled:
    if match.column is None:
        raise StepFailed("column_missing", {"table_id": table.id})
    return _value(step, table, match.column, match.value)


def _matching(step: Step, table: DataTable, column: str, value: Any, *, lock: bool) -> Optional[DataTableRow]:
    found = rows_repository.rows_with(
        step.db, table.id, table.organisation_id, column, [value], lock=lock, limit=2
    ) if value is not None else []
    if len(found) > 1:
        raise _failed("row_ambiguous", table, column)
    return found[0] if found else None


def _filled_from_now(step: Step, table: DataTable, rules: dict[str, Any]) -> dict[str, Filled]:
    """Call it with the row held: a value can be worked out from the row
    itself ("one less"), and another run may have changed it since it was read."""
    step._read_rows.clear()
    return _filled(step, table, rules)


def _place(step: Step) -> tuple[int, str]:
    """The step, the same in every run of a family (WorkflowTableRow.path)."""
    at, nodes = step.instance, [step.node.id]
    while at.parent_id is not None:
        parent = repository.get_instance(step.db, at.parent_id, at.organisation_id)
        nodes.append(parent.current_node_id)  # it waits at the node that started this one
        at = parent
    return at.id, ".".join(reversed(nodes))


def _made(step: Step, table: DataTable) -> Optional[DataTableRow]:
    """The row this step made before, held for a change."""
    row_id = table_repository.made_by(step.db, *_place(step), table.id, table.organisation_id)
    if row_id is None:
        return None
    return next(iter(rows_repository.rows_with(step.db, table.id, table.organisation_id, "id", [row_id], lock=True)), None)


# --- writing -------------------------------------------------------------------------


def _holds_anonymous(step: Step) -> bool:
    """Who sent the response must not be told. Its form can't be made anonymous
    until this is saved, and not afterwards (forms.service._ensure_may_be_anonymous)."""
    submission = step.submission
    held = forms_repository.hold_forms(step.db, {submission.form_id}, step.instance.organisation_id)
    form = held.get(submission.form_id)
    return form is None or behaviour.is_anonymous(form) or context.is_anonymous(submission)


def _ensure_links_lead(step: Step, table: DataTable, before: dict[str, Any], after: dict[str, Any]) -> None:
    """Each link being set names a row, held so that nobody deletes it meanwhile."""
    links = [
        (c["table_id"], after[c["key"]], c["key"]) for c in table.definition["columns"]
        if c["type"] == "link" and c["key"] in after and after[c["key"]] != before.get(c["key"])
    ]
    for target, row_id, key in sorted(links):
        if not rows_repository.existing_rows(step.db, target, table.organisation_id, [row_id], hold=True):
            raise _failed("row_link_missing", table, key)


def merged(table: DataTable, before: Optional[dict[str, Any]], filled: dict[str, Any]) -> dict[str, Any]:
    """The row with these columns filled. `before`: what it held, None for a new one."""
    data = {key: value for key, value in (before or {}).items() if key not in filled}
    data |= {key: value for key, value in filled.items() if value is not None}
    for column in table.definition["columns"]:
        # a row somebody else left without one isn't this step's to refuse
        if column["required"] and column["key"] not in data and (before is None or column["key"] in filled):
            raise _failed("row_value_missing", table, column["key"])
    return data


def _save(
    step: Step, table: DataTable, row: Optional[DataTableRow], filled: dict[str, Filled], *, anonymous: bool,
) -> DataTableRow:
    """A row nobody is named on: a workflow wrote it. One from an anonymous
    response has only the day, as its time could say who was there then."""
    before = row.data if row is not None else {}
    data = merged(table, row.data if row is not None else None, {key: value for key, (value, _) in filled.items()})
    _ensure_links_lead(step, table, before, data)
    day = context.by_day(_now()) if anonymous else None
    if row is None:
        times = {"created_at": day, "updated_at": day} if anonymous else {}
        return rows_repository.add(step.db, DataTableRow(
            organisation_id=table.organisation_id, table_id=table.id, data=data, **times,
        ))
    if data != row.data:
        row.data, row.updated_by = data, None
        if anonymous:
            row.updated_at = day
            flag_modified(row, "updated_at")  # the same day again would be taken for no change, and get the time
        step.db.flush()
    return row


def _note(
    step: Step, table: DataTable, row: DataTableRow, filled: dict[str, Filled], *, created: bool, found_by: set[int],
) -> None:
    """Keeps which row this step has now, and whose answers it put in it."""
    instance, db = step.instance, step.db
    organisation_id = instance.organisation_id
    root_id, path = _place(step)
    table_repository.let_go(db, instance.id, organisation_id, node_id=step.node.id)
    kept = table_repository.step_row(db, root_id, path, row.id, organisation_id)
    if kept is None:
        kept = WorkflowTableRow(
            organisation_id=organisation_id, root_id=root_id, path=path, table_id=table.id, row_id=row.id,
            created=created,
        )
        db.add(kept)
    kept.instance_id, kept.node_id = instance.id, step.node.id
    kept.step_number, kept.is_current = instance.step_number + 1, True
    db.flush()
    own = {instance.submission_id} - {None}
    table_repository.forget_found(db, kept.id, organisation_id)
    table_repository.add_sources(db, organisation_id, None, own | found_by, table_row_id=kept.id)
    if filled:
        rows_repository.forget_sources(db, organisation_id, [row.id], filled)
    for key, (value, others) in filled.items():
        if value is not None:
            table_repository.add_sources(db, organisation_id, key, own | others, table_row_id=kept.id)
    db.flush()


def _told(table_id: Optional[int], result: str, columns: Any = ()) -> dict[str, Any]:
    """For the audit log. Not which row: the log outlives the response, and
    would go on saying whose row it was about."""
    keys = sorted(columns)
    return {"table_id": table_id, "result": result,
            **({"columns": keys[:LOGGED_COLUMNS], "column_count": len(keys)} if keys else {})}


def _none(step: Step, table_id: Optional[int], result: str = "none") -> dict[str, Any]:
    table_repository.let_go(step.db, step.instance.id, step.instance.organisation_id, node_id=step.node.id)
    return _told(table_id, result)


def _is_anonymised(step: Step) -> bool:
    return step.submission.anonymised_at is not None


@action("table.insert_row")
def insert_row(step: Step, config: InsertRow) -> dict[str, Any]:
    if _is_anonymised(step):
        return _none(step, config.table_id, "anonymised")
    anonymous = _holds_anonymous(step)
    table = _table(step, config.table_id)
    made = _made(step, table)
    filled = _filled_from_now(step, table, config.values)
    row = _save(step, table, made, filled, anonymous=anonymous)
    _note(step, table, row, filled, created=made is None, found_by=set())
    return _told(table.id, "created" if made is None else "updated", filled)


@action("table.update_row")
def update_row(step: Step, config: UpdateRow) -> dict[str, Any]:
    if _is_anonymised(step):
        return _none(step, config.table_id, "anonymised")
    anonymous = _holds_anonymous(step)
    table = _table(step, config.table_id)
    value, others = _sought(step, table, config.match)
    row = _matching(step, table, config.match.column, value, lock=True)
    if row is None:
        return _none(step, table.id)
    filled = _filled_from_now(step, table, config.values)
    _save(step, table, row, filled, anonymous=anonymous)
    _note(step, table, row, filled, created=False, found_by=others)
    return _told(table.id, "updated", filled)


@action("table.upsert_row")
def upsert_row(step: Step, config: UpsertRow) -> dict[str, Any]:
    if _is_anonymised(step):
        return _none(step, config.table_id, "anonymised")
    anonymous = _holds_anonymous(step)
    table = _table(step, config.table_id)
    column = config.match.column
    value, others = _sought(step, table, config.match)
    if value is None or column == "id":
        raise _failed("row_value_missing", table, column)  # the row it adds couldn't be found again
    table_repository.hold_value(step.db, table.id, column, value)
    row, created = _matching(step, table, column, value, lock=True), False
    added: dict[str, Filled] = {}
    if row is None:
        # none has the value: the row this step made before gets it, unless it
        # has become somebody else's too, or a new one
        row = _made(step, table)
        if row is not None and not table_repository.is_only_its(step.db, row, _place(step)[0]):
            table_repository.leave(step.db, *_place(step), row.id, table.organisation_id)
            row = None
        created = row is None
        added = {column: (value, others)}
    filled = {**added, **_filled_from_now(step, table, config.values)}
    row = _save(step, table, row, filled, anonymous=anonymous)
    _note(step, table, row, filled, created=created, found_by=others)
    return _told(table.id, "created" if created else "updated", filled)


@action("table.find_row")
def find_row(step: Step, config: FindRow) -> dict[str, Any]:
    if _is_anonymised(step):
        return _none(step, config.table_id, "anonymised")
    table = _table(step, config.table_id)
    value, others = _sought(step, table, config.match)
    row = _matching(step, table, config.match.column, value, lock=False)
    if row is None:
        return _none(step, table.id)
    _note(step, table, row, {}, created=False, found_by=others)
    return _told(table.id, "found")
