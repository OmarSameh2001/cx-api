"""Data tables (T3.4.5): their definitions, their rows, and who may reach them.

data_tables:update manages definitions and reaches every table's rows. Anyone
else needs data_tables:read and a role named in the table's access: `read` to
see it, `write` to see and change its rows. A table the caller may not see is
a 404, like another organisation's; one they may see but not write is a 403.

The organisation and role always come from the token. The audit log gets
column keys, never values.
"""

from typing import Any, Optional

from fastapi import status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.dto import Page
from common.errors import AppError
from common.fingerprint import fingerprint, wanted_by
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.roles import repository as roles_repository
from modules.schemas.dto import Table

from . import repository, values
from .dto import RowRead, TableCreate, TableRead, TableSummary, TableUpdate
from .model import DataTable, DataTableRow

MAX_FILTERS = 20
# how many column keys an audit entry names
LOGGED_COLUMNS = 20
OPERATORS = {
    "text": {"eq", "ne", "lt", "lte", "gt", "gte", "contains", "empty"},
    "number": {"eq", "ne", "lt", "lte", "gt", "gte", "empty"},
    "boolean": {"eq", "ne", "empty"},
    "date": {"eq", "ne", "lt", "lte", "gt", "gte", "empty"},
    "datetime": {"eq", "ne", "lt", "lte", "gt", "gte", "empty"},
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


def _get(db: Session, table_id: int, employee: EmployeePrincipal) -> DataTable:
    row = repository.get_table(db, table_id, employee.organisation_id)
    if row is None or not _may(row, employee, "read"):
        raise AppError(404, "data_tables.not_found")
    return row


def _locked(db: Session, table_id: int, employee: EmployeePrincipal, *, shared: bool = False) -> DataTable:
    repository.lock_table(db, table_id, employee.organisation_id, shared=shared)
    return _get(db, table_id, employee)


def _writable(db: Session, table_id: int, employee: EmployeePrincipal) -> DataTable:
    """The table, its definition held still while a row is written."""
    row = _locked(db, table_id, employee, shared=True)
    if not _may(row, employee, "write"):
        raise AppError(403, "data_tables.write_denied")
    return row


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
    _ensure_definition_allowed(db, payload.definition, employee.organisation_id)
    _ensure_name_free(db, employee.organisation_id, payload.name)
    try:
        row = repository.add(db, DataTable(
            organisation_id=employee.organisation_id, name=payload.name, description=payload.description or None,
            definition=payload.definition.to_json(), created_by=employee.id,
        ))
        audit.record_created(db, row, data=_log_data(row))
        return _commit_table(db, row, employee)
    except IntegrityError:
        # the same name made at the same moment by another request
        db.rollback()
        raise AppError(409, "data_tables.name_taken", name=payload.name) from None


def _ensure_rows_fit(db: Session, row: DataTable, definition: dict[str, Any]) -> None:
    """A change of columns must leave every stored row valid."""
    old = {c["key"]: c for c in row.definition["columns"]}
    new = {c["key"]: c for c in definition["columns"]}

    def found(key: str, *, with_value: bool) -> bool:
        return repository.any_row(db, row.id, row.organisation_id, key, with_value=with_value)

    for key, column in old.items():
        if key not in new or new[key]["type"] != column["type"]:
            if found(key, with_value=True):
                raise AppError(409, "data_tables.column_in_use", column=key)
    for key, column in new.items():
        if column["required"] and not old.get(key, {}).get("required") and found(key, with_value=False):
            raise AppError(409, "data_tables.rows_lack_value", column=key)


def update_table(
    db: Session, table_id: int, payload: TableUpdate, employee: EmployeePrincipal, *, if_match: Optional[str]
) -> TableRead:
    row = _locked(db, table_id, employee)
    wanted = wanted_by(if_match)
    if wanted is None:
        raise AppError(status.HTTP_428_PRECONDITION_REQUIRED, "data_tables.if_match_required")
    if wanted != _etag(row):
        raise AppError(409, "data_tables.changed")
    sent = payload.model_fields_set
    definition = row.definition
    if "definition" in sent:
        _ensure_definition_allowed(
            db, payload.definition, employee.organisation_id, stored=row.definition["access"]
        )
        definition = payload.definition.to_json()
        _ensure_rows_fit(db, row, definition)
    if "name" in sent:
        _ensure_name_free(db, employee.organisation_id, payload.name, keep_id=row.id)
    before = audit.snapshot(row)
    changed = definition != row.definition
    access_changed = definition["access"] != row.definition["access"]
    if "name" in sent:
        row.name = payload.name
    if "description" in sent:
        row.description = payload.description or None
    row.definition = definition
    data = _log_data(row, definition_changed=changed, access_changed=access_changed)
    try:
        if audit.record_changes(db, row, before, data=data) is None and changed:
            audit.record(db, "data_table.updated", entity=row, data=data)
        return _commit_table(db, row, employee)
    except IntegrityError:
        db.rollback()
        raise AppError(409, "data_tables.name_taken", name=payload.name) from None


def delete_table(db: Session, table_id: int, employee: EmployeePrincipal) -> None:
    row = _locked(db, table_id, employee)
    rows = repository.count_rows(db, row.id, employee.organisation_id)
    audit.record_deleted(db, row, data=_log_data(row, rows=rows))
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


def list_rows(
    db: Session, table_id: int, employee: EmployeePrincipal, *, filters: list[str], sort: str, order: str,
    limit: int, offset: int,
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
    return Page(items=[RowRead.model_validate(r) for r in rows], total=total, limit=limit, offset=offset)


def _row(db: Session, table: DataTable, row_id: int, *, lock: bool = False) -> DataTableRow:
    row = repository.get_row(db, table.id, row_id, table.organisation_id, lock=lock)
    if row is None:
        raise AppError(404, "data_tables.row_not_found")
    return row


def get_row(db: Session, table_id: int, row_id: int, employee: EmployeePrincipal) -> RowRead:
    return RowRead.model_validate(_row(db, _get(db, table_id, employee), row_id))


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
    row = repository.add(db, DataTableRow(
        organisation_id=table.organisation_id, table_id=table.id, data=_merged(table, {}, sent),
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
    changed = {k for k in {*data, *row.data} if data.get(k) != row.data.get(k)}
    if changed:
        row.data = data
        row.updated_by = employee.id
        _log_row(db, "data_table.row_updated", table, row.id, changed)
    return _commit_row(db, row)


def delete_row(db: Session, table_id: int, row_id: int, employee: EmployeePrincipal) -> None:
    table = _writable(db, table_id, employee)
    row = _row(db, table, row_id, lock=True)
    _log_row(db, "data_table.row_deleted", table, row.id, row.data)
    repository.delete(db, row)
    db.commit()
