"""A query on rows that aren't responses (T4.6.6): runs and tasks of a
workflow, a data table, a dataset's rows, or a table of an outside database.

`Rows` says what each field reads; here it becomes one statement, by the same
rules as a form's (compiler.py, whose conditions this uses). The inner query
has one column per field and every limit on what may be read; the rest sees
nothing but those columns. Written for Postgres or for MySQL.
"""

from dataclasses import dataclass, field
from typing import Any, Optional, Sequence, Union

from sqlalchemy import Date, cast, func, literal_column, select
from sqlalchemy.sql import Select

from common.errors import AppError
from modules.schemas.dto import Query

from .calculated import Plan
from .compiler import _aggregate, _Compiler, behind
from .sources import SourceField


@dataclass(frozen=True)
class Rows:
    fields: dict[str, SourceField]
    # what each field reads, by its name
    columns: dict[str, Any]
    # the tables they are in, and what limits the rows
    table: Any
    where: Sequence[Any] = field(default=())
    mysql: bool = False
    # the record a row is about, for whoever asks what is behind a chart
    record: Any = None


class _RowsCompiler(_Compiler):
    def __init__(self, rows: Rows, inner: Any, names: dict[str, str]):
        super().__init__(rows.fields, None, inner)
        self.names, self.mysql = names, rows.mysql
        self.collation = "utf8mb4_bin" if rows.mysql else "C"

    def _value(self, f: SourceField):
        return self.r[self.names[f.name]]

    def _answered(self, f: SourceField):
        return self._value(f).is_not(None)

    def _is_null(self, f: SourceField):
        return self._value(f).is_(None)

    def dimension(self, d, path: str):
        value = super().dimension(d, path) if not self.mysql or d.bucket in (None, "day") else None
        if value is not None:
            return value
        f = self.field(d.field, path)
        if not f.dimension:
            raise AppError(422, "dashboards.not_a_dimension", path=path)
        if f.type != "date":
            raise AppError(422, "dashboards.bucket_not_date", path=path)
        return _first_day(self._value(f), d.bucket)


def _first_day(day: Any, bucket: str) -> Any:
    """MySQL has no date_trunc. Weeks start on Monday, as Postgres' do."""
    if bucket == "week":
        return func.subdate(day, func.weekday(day))
    month = {
        "month": func.month(day), "quarter": func.quarter(day) * 3 - 2, "year": 1,
    }[bucket]
    return func.str_to_date(func.concat(func.year(day), "-", month, "-01"), "%Y-%c-%d")


def day_of(moment: Any, timezone: str) -> Any:
    """The day a moment is on in the organisation's calendar."""
    return cast(func.timezone(timezone, moment), Date)


def compile_rows(
    query: Union[Query, Plan], rows: Rows, *, filters: Sequence[tuple[SourceField, list[Any]]] = (),
    path: str = "query", at: Optional[dict[str, Any]] = None,
) -> Select:
    """As compiler.compile_query: columns d0, m0..., one row past the limit,
    and a 422 for a query the source can't answer. With `at`, the ids of
    `rows.record` behind that mark."""
    keys = [d.field for d in query.dimensions] + [m.name for m in query.measures]
    if len(set(keys)) != len(keys):
        raise AppError(422, "dashboards.duplicate_column", path=path)
    names = {name: f"c{i}" for i, name in enumerate(rows.fields)}
    inner = (
        select(
            *(rows.columns[name].label(label) for name, label in names.items()),
            *([rows.record.label("record")] if at is not None else []),
        )
        .select_from(rows.table).where(*rows.where).subquery("r")
    )
    c = _RowsCompiler(rows, inner, names)
    dims = {f"d{i}": c.dimension(d, f"{path}.dimensions[{i}]") for i, d in enumerate(query.dimensions)}
    inputs = {f"m{i}": c.measure(m, f"{path}.measures[{i}]") for i, m in enumerate(query.measures)}
    where = [c.any_of(f, values) for f, values in filters]
    if query.filters is not None:
        where.append(c.condition(query.filters, f"{path}.filters"))
    x = select(
        # counting the rows needs no column of its own
        literal_column("1").label("one") if at is None else inner.c.record.label("record"),
        *(column.label(name) for name, column in {**dims, **inputs}.items() if column is not None),
    ).select_from(inner).where(*where).subquery("x")
    if at is not None:
        return (
            select(x.c.record.label("id")).distinct().where(*behind(x, inputs, at))
            .order_by(x.c.record.desc()).limit(query.limit + 1)
        )

    groups = {d.field: x.c[f"d{i}"] for i, d in enumerate(query.dimensions)}
    measures = {
        m.name: _aggregate(m.agg, x.c[f"m{i}"] if inputs[f"m{i}"] is not None else None)
        for i, m in enumerate(query.measures)
    }
    shown = {**groups, **measures}
    asked = {s.by for s in query.sort}
    order = []
    for name, descending in [
        *((s.by, s.direction == "desc") for s in query.sort), *((name, False) for name in groups if name not in asked),
    ]:
        column = shown[name]
        # nulls last, which MySQL has no words for
        order += [column.is_(None), column.desc() if descending else column.asc()]
    labels = [*(f"d{i}" for i in range(len(groups))), *(f"m{i}" for i in range(len(measures)))]
    stmt = select(*(column.label(label) for label, column in zip(labels, shown.values()))).select_from(x)
    if groups:
        stmt = stmt.group_by(*groups.values())
    return stmt.order_by(*order).limit(query.limit + 1)
