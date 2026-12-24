"""Every query is for one organisation, on top of row-level security. Column
keys and values are always sent as parameters."""

from typing import Any, NamedTuple, Optional

from sqlalchemy import Numeric, case, cast, func, not_, or_, select
from sqlalchemy.orm import Session

from .model import DataTable, DataTableRow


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


# --- rows ------------------------------------------------------------------------


def _rows_of(table_id: int, organisation_id: int) -> list:
    return [DataTableRow.table_id == table_id, DataTableRow.organisation_id == organisation_id]


def get_row(db: Session, table_id: int, row_id: int, organisation_id: int, *, lock: bool = False
            ) -> Optional[DataTableRow]:
    stmt = select(DataTableRow).where(*_rows_of(table_id, organisation_id), DataTableRow.id == row_id)
    if lock:
        stmt = stmt.with_for_update()
    return db.execute(stmt).scalar_one_or_none()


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
    if column_type == "number":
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
