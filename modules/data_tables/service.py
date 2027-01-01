"""Data tables (T3.4.5): their definitions, their rows, and who may reach them.

data_tables:update manages definitions and reaches every table's rows. Anyone
else needs data_tables:read and a role named in the table's access: `read` to
see it, `write` to see and change its rows. A table the caller may not see is
a 404, like another organisation's; one they may see but not write is a 403.

A link column holds the id of a row of another table, or of its own (E4.3).
To set one, the caller has to be able to read the table it names, and a row or
table they can't see reads as one that isn't there. A label for it is given
only from tables they may read. That something links to a row is said when it
is deleted, but not what does.

The organisation and role always come from the token. The audit log gets
column keys, never values.
"""

from typing import Any, Iterable, Optional

from fastapi import status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.dto import Page
from common.errors import AppError
from common.fingerprint import fingerprint, wanted_by
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.employees import repository as employees_repository
from modules.roles import repository as roles_repository
from modules.schemas.dto import Table
from modules.workflows import repository as workflows_repository
from modules.workflows import table_use

from . import repository, values
from .dto import (
    RowRead, TableCreate, TableRead, TableSummary, TableUpdate, TableUsage, VersionRead, WorkflowUse,
)
from .model import DataTable, DataTableRow

MAX_FILTERS = 20
# how many column keys an audit entry names
LOGGED_COLUMNS = 20
# how much of a linked row's text a label shows
LABEL_CHARS = 200
OPERATORS = {
    "text": {"eq", "ne", "lt", "lte", "gt", "gte", "contains", "empty"},
    "number": {"eq", "ne", "lt", "lte", "gt", "gte", "empty"},
    "boolean": {"eq", "ne", "empty"},
    "date": {"eq", "ne", "lt", "lte", "gt", "gte", "empty"},
    "datetime": {"eq", "ne", "lt", "lte", "gt", "gte", "empty"},
    "link": {"eq", "ne", "empty"},
}


# --- who may do what -------------------------------------------------------------


def _manages(employee: EmployeePrincipal) -> bool:
    return "data_tables:update" in employee.permissions


def _may(row: DataTable, employee: EmployeePrincipal, kind: str) -> bool:
    """kind: "read" or "write". Writing implies reading."""
    if _manages(employee):
        return True
    if "data_tables:read" not in employee.permissions or employee.role_id is None:
        return False
    access = row.definition["access"]
    allowed = access["write"] if kind == "write" else [*access["read"], *access["write"]]
    return employee.role_id in allowed


def may_reach(row: DataTable, employee: EmployeePrincipal, *, write: bool = False) -> bool:
    """For who publishes a workflow that reads or writes the table."""
    return _may(row, employee, "write" if write else "read")


def _get(db: Session, table_id: int, employee: EmployeePrincipal) -> DataTable:
    row = repository.get_table(db, table_id, employee.organisation_id)
    if row is None or not _may(row, employee, "read"):
        raise AppError(404, "data_tables.not_found")
    return row


# for charts (E4.6)
get_readable = _get


def _locked(db: Session, table_id: int, employee: EmployeePrincipal, *, shared: bool = False) -> DataTable:
    repository.lock_table(db, table_id, employee.organisation_id, shared=shared)
    return _get(db, table_id, employee)


def _writable(db: Session, table_id: int, employee: EmployeePrincipal, *, shared: bool = True) -> DataTable:
    """The table, its definition held still while rows are written. Not
    `shared`: nobody else writes rows meanwhile."""
    row = _locked(db, table_id, employee, shared=shared)
    if not _may(row, employee, "write"):
        raise AppError(403, "data_tables.write_denied")
    return row


def _readable(db: Session, table_ids: Iterable[int], employee: EmployeePrincipal) -> dict[int, DataTable]:
    """Those of the tables the caller may read."""
    found = repository.get_tables(db, sorted(set(table_ids)), employee.organisation_id)
    return {i: t for i, t in found.items() if _may(t, employee, "read")}


def readable_tables(db: Session, employee: EmployeePrincipal) -> list[DataTable]:
    """Every table the caller may read, by name."""
    if not _manages(employee) and "data_tables:read" not in employee.permissions:
        return []
    rows, _ = repository.list_tables(
        db, employee.organisation_id, role_id=employee.role_id, everything=_manages(employee), limit=1000,
    )
    return rows


def readable_ids(db: Session, table_ids: Iterable[int], employee: EmployeePrincipal) -> set[int]:
    """Those of the tables the caller may read, for what is told about them elsewhere."""
    wanted = set(table_ids)
    return set(_readable(db, wanted, employee)) if wanted else set()


# --- tables ----------------------------------------------------------------------


def _etag(row: DataTable) -> str:
    return fingerprint({"name": row.name, "description": row.description, "definition": row.definition})


def _summary(row: DataTable, employee: EmployeePrincipal) -> dict[str, Any]:
    return {
        "id": row.id, "name": row.name, "description": row.description, "created_by": row.created_by,
        "created_at": row.created_at, "updated_at": row.updated_at, "can_write": _may(row, employee, "write"),
    }


def _read(row: DataTable, employee: EmployeePrincipal) -> TableRead:
    return TableRead(**_summary(row, employee), definition=row.definition, etag=_etag(row))


def list_tables(
    db: Session, employee: EmployeePrincipal, *, q: Optional[str], limit: int, offset: int
) -> Page[TableSummary]:
    rows, total = repository.list_tables(
        db, employee.organisation_id, role_id=employee.role_id, everything=_manages(employee), q=q,
        limit=limit, offset=offset,
    )
    return Page(items=[TableSummary(**_summary(r, employee)) for r in rows], total=total, limit=limit, offset=offset)


def get_table(db: Session, table_id: int, employee: EmployeePrincipal) -> TableRead:
    return _read(_get(db, table_id, employee), employee)


def list_versions(
    db: Session, table_id: int, employee: EmployeePrincipal, *, limit: int, offset: int
) -> Page[VersionRead]:
    table = _get(db, table_id, employee)
    rows, total = repository.list_versions(db, table.id, employee.organisation_id, limit=limit, offset=offset)
    names = employees_repository.names_in_organisation(
        db, sorted({r.changed_by for r in rows} - {None}), employee.organisation_id
    )
    items = [
        VersionRead.model_validate(r).model_copy(update={"changed_by_name": names.get(r.changed_by)}) for r in rows
    ]
    return Page(items=items, total=total, limit=limit, offset=offset)


def column_users(db: Session, table_id: int, organisation_id: int) -> list[WorkflowUse]:
    """The workflows that use the table, with the columns each one names: by
    what runs, and by the versions that runs which aren't over are on. Also
    those that only read it through a link of another table."""
    versions = workflows_repository.versions_in_use(db, organisation_id)
    named = {i for _, _, document in versions for i in table_use.table_ids(document)}
    definitions = {
        i: t.definition for i, t in repository.get_tables(db, sorted(named), organisation_id).items()
    } if named else {}
    found: dict[int, WorkflowUse] = {}
    for workflow_id, name, document in versions:
        use = table_use.uses(document, definitions).get(table_id)
        if use is None:
            continue
        before = found.get(workflow_id)
        found[workflow_id] = WorkflowUse(
            id=workflow_id, name=name, columns=sorted(use.columns.union(before.columns if before else ())),
            adds=[*(before.adds if before else []), *use.adds],
        )
    return list(found.values())


def usage(db: Session, table_id: int, employee: EmployeePrincipal) -> TableUsage:
    """What a change of the table's columns, or deleting it, would touch."""
    table = _get(db, table_id, employee)
    users = column_users(db, table.id, employee.organisation_id)
    named = "workflows:read" in employee.permissions
    return TableUsage(count=len(users), workflows=users if named else [])


def _ensure_confirmed(users: list[WorkflowUse], confirm: bool) -> None:
    # how many, not which: the caller may not be allowed to see workflows
    if users and not confirm:
        raise AppError(409, "data_tables.used_by_workflows", count=len(users))


def _linked_tables(definition: Table) -> set[int]:
    return {c.table_id for c in definition.columns if c.type == "link"}


def _hold_tables(db: Session, linked: set[int], employee: EmployeePrincipal, *, own: Optional[int] = None) -> None:
    """Holds the tables a definition links to, so none is deleted while it is
    saved, and the table itself alone. Always by id: two tables that are made
    to link to each other would otherwise each wait for the other."""
    for table_id in sorted(linked | ({own} if own is not None else set())):
        repository.lock_table(db, table_id, employee.organisation_id, shared=table_id != own)


def _ensure_links_allowed(db: Session, definition: Table, employee: EmployeePrincipal) -> None:
    linked = _linked_tables(definition)
    if not linked:
        return
    readable = _readable(db, linked, employee)
    for column in definition.columns:
        if column.type == "link" and column.table_id not in readable:
            raise AppError(422, "data_tables.link_table_not_found", column=column.key)


def _ensure_definition_allowed(
    db: Session, definition: Table, organisation_id: int, *, stored: Optional[dict] = None
) -> None:
    """`stored` is the access the table has now. An id already there isn't
    checked again, so a role deleted since doesn't block other changes; it
    grants nobody anything, as no employee holds it and ids aren't reused."""
    if any(c.key == "id" for c in definition.columns):
        # sort=id means the row's own id
        raise AppError(422, "data_tables.reserved_column", column="id")
    kept = {*stored["read"], *stored["write"]} if stored else set()
    named = sorted({*definition.access.read, *definition.access.write} - kept)
    unknown = set(named) - roles_repository.ids_in_organisation(db, named, organisation_id)
    if unknown:
        raise AppError(422, "data_tables.unknown_roles", ids=", ".join(map(str, sorted(unknown))))


def _ensure_name_free(db: Session, organisation_id: int, name: str, keep_id: Optional[int] = None) -> None:
    found = repository.get_by_name(db, organisation_id, name)
    if found is not None and found.id != keep_id:
        raise AppError(409, "data_tables.name_taken", name=name)


def _log_columns(keys: list[str]) -> dict[str, Any]:
    """The first keys and how many there are: an entry too large is replaced by
    its size, which would lose the row and the title with it."""
    return {"columns": keys[:LOGGED_COLUMNS], "column_count": len(keys)}


def _log_data(row: DataTable, **more: Any) -> dict[str, Any]:
    return {"title": row.name, **_log_columns([c["key"] for c in row.definition["columns"]]), **more}


def _commit_table(db: Session, row: DataTable, employee: EmployeePrincipal) -> TableRead:
    """Read back while the lock is held, so the etag is this save's."""
    db.flush()
    db.refresh(row)
    saved = _read(row, employee)
    db.commit()
    return saved


def create_table(db: Session, payload: TableCreate, employee: EmployeePrincipal) -> TableRead:
    _hold_tables(db, _linked_tables(payload.definition), employee)
    _ensure_definition_allowed(db, payload.definition, employee.organisation_id)
    _ensure_links_allowed(db, payload.definition, employee)
    _ensure_name_free(db, employee.organisation_id, payload.name)
    try:
        row = repository.add(db, DataTable(
            organisation_id=employee.organisation_id, name=payload.name, description=payload.description or None,
            definition=payload.definition.to_json(), created_by=employee.id,
        ))
        repository.add_version(db, row, employee.id)
        audit.record_created(db, row, data=_log_data(row))
        return _commit_table(db, row, employee)
    except IntegrityError:
        # the same name made at the same moment by another request
        db.rollback()
        raise AppError(409, "data_tables.name_taken", name=payload.name) from None


def _replaced(old: dict[str, Any], new: Optional[dict[str, Any]]) -> bool:
    """Whether the column is gone, or holds something else now."""
    return new is None or (new["type"], new.get("table_id")) != (old["type"], old.get("table_id"))


def _ensure_rows_fit(db: Session, row: DataTable, definition: dict[str, Any]) -> None:
    """A change of columns must leave every stored row valid. A column that
    becomes a link, or links to another table, starts empty: its old values
    were never held as that table's rows."""
    old = {c["key"]: c for c in row.definition["columns"]}
    new = {c["key"]: c for c in definition["columns"]}

    def found(key: str, *, with_value: bool) -> bool:
        return repository.any_row(db, row.id, row.organisation_id, key, with_value=with_value)

    for key, column in old.items():
        if _replaced(column, new.get(key)) and found(key, with_value=True):
            raise AppError(409, "data_tables.column_in_use", column=key)
    for key, column in new.items():
        if column["required"] and not old.get(key, {}).get("required") and found(key, with_value=False):
            raise AppError(409, "data_tables.rows_lack_value", column=key)


def update_table(
    db: Session, table_id: int, payload: TableUpdate, employee: EmployeePrincipal, *, if_match: Optional[str],
    confirm: bool = False,
) -> TableRead:
    sent = payload.model_fields_set
    _hold_tables(db, _linked_tables(payload.definition) if "definition" in sent else set(), employee, own=table_id)
    row = _get(db, table_id, employee)
    wanted = wanted_by(if_match)
    if wanted is None:
        raise AppError(status.HTTP_428_PRECONDITION_REQUIRED, "data_tables.if_match_required")
    if wanted != _etag(row):
        raise AppError(409, "data_tables.changed")
    definition = row.definition
    users: list[WorkflowUse] = []
    if "definition" in sent:
        _ensure_definition_allowed(
            db, payload.definition, employee.organisation_id, stored=row.definition["access"]
        )
        _ensure_links_allowed(db, payload.definition, employee)
        definition = payload.definition.to_json()
        _ensure_rows_fit(db, row, definition)
        new = {c["key"]: c for c in definition["columns"]}
        replaced = {c["key"] for c in row.definition["columns"] if _replaced(c, new.get(c["key"]))}
        old = {c["key"] for c in row.definition["columns"] if c["required"]}
        # a step that adds rows without one would stop its runs
        needed = {c["key"] for c in definition["columns"] if c["required"]} - old
        if replaced or needed:
            users = [
                u for u in column_users(db, row.id, row.organisation_id)
                if replaced & set(u.columns) or any(needed - filled for filled in u.adds)
            ]
            _ensure_confirmed(users, confirm)
    if "name" in sent:
        _ensure_name_free(db, employee.organisation_id, payload.name, keep_id=row.id)
    before = audit.snapshot(row)
    changed = definition != row.definition
    if changed and not repository.list_versions(db, row.id, row.organisation_id, limit=1, offset=0)[1]:
        # made by an older API, which kept none: what it was so far, as the migration does
        repository.add_version(db, row, None, since=row.updated_at)
    access_changed = definition["access"] != row.definition["access"]
    if "name" in sent:
        row.name = payload.name
    if "description" in sent:
        row.description = payload.description or None
    row.definition = definition
    data = _log_data(row, definition_changed=changed, access_changed=access_changed)
    if users:
        data["workflows_affected"] = len(users)
    try:
        if changed:
            data["version"] = repository.add_version(db, row, employee.id)
        if audit.record_changes(db, row, before, data=data) is None and changed:
            audit.record(db, "data_table.updated", entity=row, data=data)
        return _commit_table(db, row, employee)
    except IntegrityError:
        db.rollback()
        raise AppError(409, "data_tables.name_taken", name=payload.name) from None


def delete_table(db: Session, table_id: int, employee: EmployeePrincipal, *, confirm: bool = False) -> None:
    from modules.dashboards import repository as dashboards_repository

    row = _locked(db, table_id, employee)
    # its own links go with it
    if set(repository.linking_columns(db, row.id, employee.organisation_id)) - {row.id}:
        raise AppError(409, "data_tables.table_linked")
    users = column_users(db, row.id, row.organisation_id)
    _ensure_confirmed(users, confirm)
    rows = repository.count_rows(db, row.id, employee.organisation_id)
    data = _log_data(row, rows=rows)
    if users:
        data["workflows_affected"] = len(users)
    audit.record_deleted(db, row, data=data)
    dashboards_repository.forget_source(db, row.organisation_id, f"table:{row.id}")
    # its rows go with it
    repository.delete(db, row)
    db.commit()


# --- row values ------------------------------------------------------------------


def _refused(kind: str, key: str) -> AppError:
    if kind == "text":
        return AppError(422, "data_tables.not_text", column=key)
    if kind == "text_too_long":
        return AppError(422, "data_tables.text_too_long", column=key, limit=values.MAX_TEXT)
    if kind == "number":
        return AppError(422, "data_tables.not_number", column=key)
    if kind == "boolean":
        return AppError(422, "data_tables.not_boolean", column=key)
    if kind == "date":
        return AppError(422, "data_tables.not_date", column=key)
    if kind == "link":
        return AppError(422, "data_tables.not_link", column=key)
    return AppError(422, "data_tables.not_datetime", column=key)


def _merged(row: DataTable, current: dict[str, Any], sent: dict[str, Any]) -> dict[str, Any]:
    """`current` with the sent values checked and put in; an empty one takes
    its column's key out."""
    columns = {c["key"]: c for c in row.definition["columns"]}
    data = dict(current)
    for key, value in sent.items():
        column = columns.get(key)
        if column is None:
            raise AppError(422, "data_tables.unknown_column", column=key[:80])
        if values.is_empty(value):
            data.pop(key, None)
            continue
        try:
            data[key] = values.stored(column["type"], value)
        except values.Invalid as exc:
            raise _refused(exc.kind, key) from None
    missing = next((k for k, c in columns.items() if c["required"] and k not in data), None)
    if missing is not None:
        raise AppError(422, "data_tables.value_required", column=missing)
    return data


def _links(table: DataTable) -> dict[str, int]:
    """The link columns and the table each one names."""
    return {c["key"]: c["table_id"] for c in table.definition["columns"] if c["type"] == "link"}


def _bad_links(
    db: Session, table: DataTable, employee: EmployeePrincipal, changes: list[tuple[dict, dict]], *, hold: bool = True
) -> list[tuple[int, str]]:
    """The links being set that lead to no row, or to none the caller may
    read, as (place in `changes`, column). Each change is a row's values
    before and after: a link left as it was isn't looked at again. `hold`
    keeps the linked rows from being deleted until this is saved."""
    links = _links(table)
    found = [
        (place, key, links[key], after[key])
        for place, (before, after) in enumerate(changes) for key in links
        if key in after and after[key] != before.get(key)
    ]
    wanted: dict[int, set[int]] = {}
    for _, _, target, value in found:
        wanted.setdefault(target, set()).add(value)
    if not wanted:
        return []
    there = {
        target: repository.existing_rows(db, target, table.organisation_id, sorted(wanted[target]), hold=hold)
        for target in sorted(_readable(db, wanted, employee))
    }
    return [(place, key) for place, key, target, value in found if value not in there.get(target, ())]


def _ensure_links_lead(
    db: Session, table: DataTable, employee: EmployeePrincipal, before: dict[str, Any], after: dict[str, Any]
) -> None:
    bad = _bad_links(db, table, employee, [(before, after)])
    if bad:
        raise AppError(422, "data_tables.link_not_found", column=bad[0][1])


# --- rows ------------------------------------------------------------------------


def _filters(columns: dict[str, dict], raw: list[str]) -> list[repository.Filter]:
    """Each `column:op:value`, split at the first two colons, so a value may
    hold more. `column:empty` needs none, or true/false."""
    if len(raw) > MAX_FILTERS:
        raise AppError(422, "data_tables.too_many_filters", limit=MAX_FILTERS)
    found = []
    for text in raw:
        parts = text.split(":", 2)
        column = columns.get(parts[0])
        if column is None or len(parts) < 2 or parts[1] not in OPERATORS[column["type"]]:
            raise AppError(422, "data_tables.bad_filter", filter=text[:80])
        key, op, type_ = parts[0], parts[1], column["type"]
        value = parts[2] if len(parts) == 3 else ""
        try:
            if op == "empty":
                value = values.from_text("boolean", value or "true")
            elif value == "":
                raise values.Invalid(type_)
            else:
                value = values.from_text(type_, value)
        except values.Invalid:
            raise AppError(422, "data_tables.bad_filter", filter=text[:80]) from None
        found.append(repository.Filter(key, type_, op, value))
    return found


def _label(db: Session, table: DataTable, rows: list[RowRead], employee: EmployeePrincipal) -> None:
    """Gives each link the first text of its row, from the tables the caller
    may read; nothing else of them."""
    links = _links(table)
    wanted: dict[int, set[int]] = {}
    for row in rows:
        row.labels = {}
        for key, target in links.items():
            if key in row.data:
                wanted.setdefault(target, set()).add(row.data[key])
    if not wanted:
        return
    texts: dict[int, dict[int, Optional[str]]] = {}
    for target, linked in _readable(db, wanted, employee).items():
        first = next((c["key"] for c in linked.definition["columns"] if c["type"] == "text"), None)
        texts[target] = {} if first is None else repository.texts_of(
            db, target, table.organisation_id, sorted(wanted[target]), first, limit=LABEL_CHARS
        )
    for row in rows:
        row.labels = {
            key: texts[target].get(row.data[key]) for key, target in links.items()
            if key in row.data and target in texts
        }


def list_rows(
    db: Session, table_id: int, employee: EmployeePrincipal, *, filters: list[str], sort: str, order: str,
    limit: int, offset: int, expand: bool = False,
) -> Page[RowRead]:
    table = _get(db, table_id, employee)
    columns = {c["key"]: c for c in table.definition["columns"]}
    by = None
    if sort != "id":
        if sort not in columns:
            raise AppError(422, "data_tables.bad_sort", column=sort[:80])
        by = (sort, columns[sort]["type"])
    rows, total = repository.list_rows(
        db, table.id, employee.organisation_id, filters=_filters(columns, filters), sort=by,
        descending=order == "desc", limit=limit, offset=offset,
    )
    items = [RowRead.model_validate(r) for r in rows]
    if expand:
        _label(db, table, items, employee)
    return Page(items=items, total=total, limit=limit, offset=offset)


def _row(
    db: Session, table: DataTable, row_id: int, *, lock: bool = False, delete: bool = False
) -> DataTableRow:
    row = repository.get_row(db, table.id, row_id, table.organisation_id, lock=lock, delete=delete)
    if row is None:
        raise AppError(404, "data_tables.row_not_found")
    return row


def get_row(
    db: Session, table_id: int, row_id: int, employee: EmployeePrincipal, *, expand: bool = False
) -> RowRead:
    table = _get(db, table_id, employee)
    row = RowRead.model_validate(_row(db, table, row_id))
    if expand:
        _label(db, table, [row], employee)
    return row


def _log_row(db: Session, action: str, table: DataTable, row_id: int, columns) -> None:
    audit.record(db, action, entity=table, data={"title": table.name, "row_id": row_id, **_log_columns(sorted(columns))})


def _commit_row(db: Session, row: DataTableRow) -> RowRead:
    db.flush()
    db.refresh(row)
    saved = RowRead.model_validate(row)
    db.commit()
    return saved


def create_row(db: Session, table_id: int, sent: dict[str, Any], employee: EmployeePrincipal) -> RowRead:
    table = _writable(db, table_id, employee)
    data = _merged(table, {}, sent)
    _ensure_links_lead(db, table, employee, {}, data)
    row = repository.add(db, DataTableRow(
        organisation_id=table.organisation_id, table_id=table.id, data=data,
        created_by=employee.id, updated_by=employee.id,
    ))
    _log_row(db, "data_table.row_created", table, row.id, row.data)
    return _commit_row(db, row)


def update_row(
    db: Session, table_id: int, row_id: int, sent: dict[str, Any], employee: EmployeePrincipal
) -> RowRead:
    table = _writable(db, table_id, employee)
    # locked, so two partial changes don't undo each other
    row = _row(db, table, row_id, lock=True)
    data = _merged(table, row.data, sent)
    _ensure_links_lead(db, table, employee, row.data, data)
    changed = {k for k in {*data, *row.data} if data.get(k) != row.data.get(k)}
    if changed:
        row.data = data
        row.updated_by = employee.id
        repository.forget_sources(db, table.organisation_id, [row.id], changed)
        _log_row(db, "data_table.row_updated", table, row.id, changed)
    return _commit_row(db, row)


def delete_row(db: Session, table_id: int, row_id: int, employee: EmployeePrincipal) -> None:
    table = _writable(db, table_id, employee)
    # held alone before looking, so nobody can link to it from here on
    row = _row(db, table, row_id, delete=True)
    links = repository.linking_columns(db, table.id, table.organisation_id)
    if repository.is_linked(db, row.id, links, table.organisation_id):
        raise AppError(409, "data_tables.row_linked")
    _log_row(db, "data_table.row_deleted", table, row.id, row.data)
    repository.delete(db, row)
    db.commit()
