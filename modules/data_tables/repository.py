"""Every query is for one organisation, on top of row-level security. Column
keys and values are always sent as parameters.

Locks are taken in one order everywhere, so nobody waits in a circle: first
the tables, by id (a change of a definition also holds the tables it links
to); then the rows being written, by id; then the rows they link to. Writing a
row and linking to it don't wait for each other, so rows that link to each
other can be changed at the same time. Only deleting a row takes it alone, and
whoever deletes waits for nothing after that.
"""

from datetime import datetime
from typing import Any, Iterable, NamedTuple, Optional, Sequence

from sqlalchemy import Numeric, and_, case, cast, delete as sql_delete, func, not_, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from modules.workflows.model import WorkflowSource, WorkflowTableRow

from .model import DataTable, DataTableRow, DataTableVersion


# what str.strip takes away, for the database to do the same
SPACES = "".join(c for c in map(chr, range(1, 0x3001)) if c.isspace())


class Filter(NamedTuple):
    key: str
    type: str  # the column's
    op: str
    value: Any


# --- tables ----------------------------------------------------------------------


def lock_table(db: Session, table_id: int, organisation_id: int, *, shared: bool = False) -> None:
    """Holds the table until the transaction ends. Writers of rows share it,
    so they don't wait for each other; a change of its definition takes it
    alone, so no row can be written while it checks them. Call it before
    loading the table."""
    db.execute(
        select(DataTable.id)
        .where(DataTable.id == table_id, DataTable.organisation_id == organisation_id)
        .with_for_update(read=shared)
    )


def get_table(db: Session, table_id: int, organisation_id: int) -> Optional[DataTable]:
    stmt = select(DataTable).where(DataTable.id == table_id, DataTable.organisation_id == organisation_id)
    return db.execute(stmt).scalar_one_or_none()


def get_tables(db: Session, table_ids: Sequence[int], organisation_id: int) -> dict[int, DataTable]:
    """Those of the ids that are tables of the organisation."""
    stmt = select(DataTable).where(DataTable.id.in_(table_ids), DataTable.organisation_id == organisation_id)
    return {t.id: t for t in db.scalars(stmt)}


def linking_columns(db: Session, table_id: int, organisation_id: int) -> dict[int, list[str]]:
    """The tables with a column that links to this one (itself too, if it
    does), and those columns' keys."""
    stmt = select(DataTable.id, DataTable.definition).where(
        DataTable.organisation_id == organisation_id,
        DataTable.definition.contains({"columns": [{"type": "link", "table_id": table_id}]}),
    )
    return {
        found: [c["key"] for c in definition["columns"] if c.get("table_id") == table_id]
        for found, definition in db.execute(stmt)
    }


def get_by_name(db: Session, organisation_id: int, name: str) -> Optional[DataTable]:
    stmt = select(DataTable).where(
        DataTable.organisation_id == organisation_id, func.lower(DataTable.name) == func.lower(name)
    )
    return db.execute(stmt).scalar_one_or_none()


def list_tables(
    db: Session, organisation_id: int, *, role_id: Optional[int] = None, everything: bool = False,
    q: Optional[str] = None, limit: int = 50, offset: int = 0,
) -> tuple[list[DataTable], int]:
    """By name. Unless `everything`, only those `role_id` may read."""
    where = [DataTable.organisation_id == organisation_id]
    if not everything:
        if role_id is None:
            return [], 0
        where.append(or_(*(
            DataTable.definition.contains({"access": {kind: [role_id]}}) for kind in ("read", "write")
        )))
    if q:
        where.append(DataTable.name.icontains(q, autoescape=True))
    total = db.scalar(select(func.count()).select_from(DataTable).where(*where)) or 0
    stmt = (
        select(DataTable).where(*where).order_by(func.lower(DataTable.name), DataTable.id)
        .limit(limit).offset(offset)
    )
    # the definition is needed for can_write
    return list(db.scalars(stmt)), total


def add(db: Session, row):
    db.add(row)
    db.flush()
    return row


def delete(db: Session, row) -> None:
    db.delete(row)


# --- versions --------------------------------------------------------------------


def add_version(
    db: Session, table: DataTable, changed_by: Optional[int], *, since: Optional[datetime] = None
) -> int:
    """Keeps the definition the table has now, as its next number. Call it
    with the table locked, or just made. `since`: when it became that, if not now."""
    last = db.scalar(select(func.max(DataTableVersion.number)).where(
        DataTableVersion.table_id == table.id, DataTableVersion.organisation_id == table.organisation_id
    ))
    row = DataTableVersion(
        organisation_id=table.organisation_id, table_id=table.id, number=(last or 0) + 1,
        definition=table.definition, changed_by=changed_by, **({"created_at": since} if since is not None else {}),
    )
    add(db, row)
    return row.number


def list_versions(
    db: Session, table_id: int, organisation_id: int, *, limit: int, offset: int
) -> tuple[list[DataTableVersion], int]:
    """The newest first."""
    where = [DataTableVersion.table_id == table_id, DataTableVersion.organisation_id == organisation_id]
    total = db.scalar(select(func.count()).select_from(DataTableVersion).where(*where)) or 0
    stmt = (
        select(DataTableVersion).where(*where).order_by(DataTableVersion.number.desc()).limit(limit).offset(offset)
    )
    return list(db.scalars(stmt)), total


# --- rows ------------------------------------------------------------------------


def _rows_of(table_id: int, organisation_id: int) -> list:
    return [DataTableRow.table_id == table_id, DataTableRow.organisation_id == organisation_id]


def get_row(
    db: Session, table_id: int, row_id: int, organisation_id: int, *, lock: bool = False, delete: bool = False
) -> Optional[DataTableRow]:
    """`lock` holds it for a change, which leaves others free to link to it.
    `delete` holds it alone: it waits for whoever is linking to it, and they
    wait for it."""
    stmt = select(DataTableRow).where(*_rows_of(table_id, organisation_id), DataTableRow.id == row_id)
    if lock or delete:
        stmt = stmt.with_for_update(key_share=not delete)
    return db.execute(stmt).scalar_one_or_none()


def rows_with(
    db: Session, table_id: int, organisation_id: int, key: str, wanted: Sequence[Any], *, lock: bool = False,
    limit: Optional[int] = None, trimmed: bool = False,
) -> list[DataTableRow]:
    """The rows whose column holds one of these values; key "id" means the
    row's own id. `lock` holds them for a change, and reads them as they are
    once held. `trimmed`: the column is text, and its outer spaces don't count."""
    if not wanted:
        return []
    if key == "id":
        held = DataTableRow.id.in_(wanted)
    elif trimmed:
        held = func.btrim(DataTableRow.data[key].astext, SPACES).in_(wanted)
    else:
        # one JSON list: a plain parameter would be read as JSON text, or as no JSON at all
        held = DataTableRow.data[key].in_(select(func.jsonb_array_elements(cast(list(wanted), JSONB))))
    stmt = (
        select(DataTableRow).where(*_rows_of(table_id, organisation_id), held)
        .order_by(DataTableRow.id).limit(limit)
    )
    if lock:
        stmt = stmt.with_for_update(key_share=True).execution_options(populate_existing=True)
    return list(db.scalars(stmt))


def row_values(db: Session, table_id: int, row_id: int, organisation_id: int) -> Optional[dict[str, Any]]:
    """What a row holds now."""
    return db.scalar(select(DataTableRow.data).where(*_rows_of(table_id, organisation_id), DataTableRow.id == row_id))


def filled_columns(db: Session, table_id: int, organisation_id: int, row_ids: Sequence[int]) -> dict[int, set[str]]:
    """The columns that hold something in these rows now, by row."""
    stmt = select(DataTableRow.id, DataTableRow.data).where(
        *_rows_of(table_id, organisation_id), DataTableRow.id.in_(row_ids)
    )
    return {row_id: set(data) for row_id, data in db.execute(stmt)}


def delete_rows(db: Session, table_id: int, organisation_id: int, row_ids: Sequence[int]) -> None:
    """Call it with the table held alone, and nothing linking to them."""
    db.execute(
        sql_delete(DataTableRow).where(*_rows_of(table_id, organisation_id), DataTableRow.id.in_(row_ids))
        .execution_options(synchronize_session=False)
    )


def forget_sources(db: Session, organisation_id: int, row_ids: Sequence[int], columns: Iterable[str]) -> None:
    """Somebody has written these columns of these rows anew: they no longer
    hold what a workflow put there, and stay when the response it came from is
    erased (workflows/table_erasure.py)."""
    of_rows = select(WorkflowTableRow.id).where(
        WorkflowTableRow.organisation_id == organisation_id, WorkflowTableRow.row_id.in_(row_ids)
    )
    db.execute(
        sql_delete(WorkflowSource)
        .where(
            WorkflowSource.organisation_id == organisation_id, WorkflowSource.table_row_id.in_(of_rows),
            WorkflowSource.name.in_(sorted(columns)),
        )
        .execution_options(synchronize_session=False)
    )


def existing_rows(
    db: Session, table_id: int, organisation_id: int, row_ids: Sequence[int], *, hold: bool
) -> set[int]:
    """Which of these are rows of the table. `hold` keeps them from being
    deleted until the transaction ends."""
    stmt = (
        select(DataTableRow.id).where(*_rows_of(table_id, organisation_id), DataTableRow.id.in_(row_ids))
        .order_by(DataTableRow.id)
    )
    if hold:
        stmt = stmt.with_for_update(read=True, key_share=True)
    return set(db.scalars(stmt))


def is_linked(db: Session, row_id: int, links: dict[int, list[str]], organisation_id: int) -> bool:
    """Whether another row links to this one. `links` are the tables and
    columns that may (linking_columns); they keep the search to those tables'
    rows, as no index helps with what a row holds under row-level security."""
    holds = [
        and_(DataTableRow.table_id == table_id, or_(*(DataTableRow.data.contains({key: row_id}) for key in keys)))
        for table_id, keys in links.items()
    ]
    if not holds:
        return False
    stmt = select(DataTableRow.id).where(
        DataTableRow.organisation_id == organisation_id, DataTableRow.id != row_id, or_(*holds)
    )
    return db.scalar(stmt.limit(1)) is not None


def texts_of(
    db: Session, table_id: int, organisation_id: int, row_ids: Sequence[int], key: str, *, limit: int
) -> dict[int, Optional[str]]:
    """One text column of these rows by their ids, cut to `limit`."""
    stmt = select(DataTableRow.id, func.left(DataTableRow.data[key].astext, limit)).where(
        *_rows_of(table_id, organisation_id), DataTableRow.id.in_(row_ids)
    )
    return {row_id: text for row_id, text in db.execute(stmt)}


def rows_after(
    db: Session, table_id: int, organisation_id: int, *, after: int, limit: int
) -> list[tuple[int, dict]]:
    """The next rows by id, as (id, data)."""
    stmt = (
        select(DataTableRow.id, DataTableRow.data)
        .where(*_rows_of(table_id, organisation_id), DataTableRow.id > after)
        .order_by(DataTableRow.id).limit(limit)
    )
    return [(row_id, data) for row_id, data in db.execute(stmt)]


def add_rows(db: Session, rows: Sequence[DataTableRow]) -> None:
    db.add_all(rows)
    db.flush()


def count_rows(db: Session, table_id: int, organisation_id: int) -> int:
    stmt = select(func.count()).select_from(DataTableRow).where(*_rows_of(table_id, organisation_id))
    return db.scalar(stmt) or 0


def any_row(db: Session, table_id: int, organisation_id: int, key: str, *, with_value: bool) -> bool:
    """Whether a row holds a value for the column, or (with_value=False) lacks one."""
    has = DataTableRow.data.has_key(key)
    stmt = select(DataTableRow.id).where(*_rows_of(table_id, organisation_id), has if with_value else not_(has))
    return db.scalar(stmt.limit(1)) is not None


def _comparable(key: str, column_type: str):
    """The column of a row as something that compares and sorts by its type;
    null where the row has no value."""
    value = DataTableRow.data[key]
    if column_type in ("number", "link"):
        # the case keeps a value of another type from failing the whole query
        return case((func.jsonb_typeof(value) == "number", cast(value.astext, Numeric)))
    if column_type == "boolean":
        return value
    if column_type in ("date", "datetime"):
        # byte order, which for their fixed width is time order
        return value.astext.collate("C")
    return value.astext


def _condition(f: Filter):
    data = DataTableRow.data
    if f.op == "empty":
        return not_(data.has_key(f.key)) if f.value else data.has_key(f.key)
    # containment: the database compares the JSON values, so 5 and 5.0 are equal
    if f.op == "eq":
        return data.contains({f.key: f.value})
    if f.op == "ne":
        return not_(data.contains({f.key: f.value}))
    if f.op == "contains":
        return data[f.key].astext.icontains(f.value, autoescape=True)
    column = _comparable(f.key, f.type)
    return {"lt": column < f.value, "lte": column <= f.value, "gt": column > f.value, "gte": column >= f.value}[f.op]


def list_rows(
    db: Session, table_id: int, organisation_id: int, *, filters: list[Filter],
    sort: Optional[tuple[str, str]] = None, descending: bool = False, limit: int = 50, offset: int = 0,
) -> tuple[list[DataTableRow], int]:
    """`sort` is a column's (key, type), or None for the id. Rows without a
    value come last either way."""
    where = [*_rows_of(table_id, organisation_id), *(_condition(f) for f in filters)]
    total = db.scalar(select(func.count()).select_from(DataTableRow).where(*where)) or 0
    order = []
    if sort is not None:
        column = _comparable(*sort)
        order.append((column.desc() if descending else column.asc()).nulls_last())
    order.append(DataTableRow.id.desc() if descending else DataTableRow.id.asc())
    stmt = select(DataTableRow).where(*where).order_by(*order).limit(limit).offset(offset)
    return list(db.scalars(stmt)), total
