"""Calculated measures (T4.7.1): a formula on a few aggregates, in the shared
rule format, kept once and used by any chart of its source.

The database works out the aggregates, each as a column of its own, and the
rule engine the formula, for every row that comes back. So a query with one
is taken apart before it is compiled (`expand`) and put together afterwards
(`put_together`).
"""

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence, Union

from common.errors import AppError
from common.services import rules
from modules.schemas.dto import CalculatedMeasure, Query

# sorted by a formula, every group has to come back first: as many as a query may ask for
MOST_ROWS = 10_000
# of the aggregates of one query, those of its formulas included
MOST_COLUMNS = 40
# for all the formulas of one answer
FORMULA_SECONDS = 2.0


@dataclass(frozen=True)
class Column:
    """An aggregate the database works out."""
    name: str
    agg: str
    field: Optional[str] = None
    # only these rows of the group
    filters: Any = None


@dataclass(frozen=True)
class Formula:
    rule: Any
    # its inputs, by name: which column each is
    inputs: Mapping[str, int]


@dataclass(frozen=True)
class Plan:
    """A query as the compilers take it, and how its answer is put together."""
    query: Query
    measures: Sequence[Column]
    sort: Sequence[Any]
    limit: int
    # for each measure of the query, its column or its formula
    parts: Sequence[Union[int, Formula]]
    # the calculated measure the rows are sorted by, and whether the highest is first
    sorted_by: Optional[tuple[int, bool]] = None

    @property
    def source(self):
        return self.query.source

    @property
    def dimensions(self):
        return self.query.dimensions

    @property
    def filters(self):
        return self.query.filters


def expand(query: Query, found: Mapping[int, CalculatedMeasure], *, path: str = "query") -> Plan:
    """`found`: the calculated measures the query may use, by id."""
    keys = [d.field for d in query.dimensions] + [m.name for m in query.measures]
    if len(set(keys)) != len(keys):
        # a row holds each column under its key
        raise AppError(422, "dashboards.duplicate_column", path=path)
    columns: list[Column] = []
    parts: list[Union[int, Formula]] = []
    for i, m in enumerate(query.measures):
        if m.agg != "calculated":
            parts.append(len(columns))
            columns.append(Column(m.name, m.agg, m.field))
            continue
        measure = found.get(m.measure_id)
        if measure is None:
            # the same for one that is gone, of another source or another organisation's
            raise AppError(422, "dashboards.measure_unavailable", path=f"{path}.measures[{i}]")
        at = len(columns)
        # no name of the request has a slash, so none is taken twice
        columns += [Column(f"{m.name}/{one.name}", one.agg, one.field, one.filters) for one in measure.inputs]
        parts.append(Formula(measure.formula, {one.name: at + j for j, one in enumerate(measure.inputs)}))
    if len(columns) > MOST_COLUMNS:
        raise AppError(422, "dashboards.too_many_measures", path=f"{path}.measures", limit=MOST_COLUMNS)

    worked_out = {m.name: i for i, m in enumerate(query.measures) if m.agg == "calculated"}
    sort, sorted_by, limit = list(query.sort), None, query.limit
    if any(s.by in worked_out for s in sort):
        first, *sort = sort
        if first.by not in worked_out or any(s.by in worked_out for s in sort):
            # the database sorts by the rest, and can't put a formula between them
            raise AppError(422, "dashboards.sort_calculated", path=f"{path}.sort")
        sorted_by, limit = (worked_out[first.by], first.direction == "desc"), MOST_ROWS
    return Plan(query, columns, sort, limit, parts, sorted_by)


def _value(formula: Formula, row: Mapping[str, Any]) -> Any:
    try:
        value = rules.evaluate(formula.rule, {name: row[f"m{at}"] for name, at in formula.inputs.items()})
    except (OverflowError, ValueError):
        return None  # past what a number can hold
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def put_together(plan: Plan, rows: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    """The rows of the query itself, with its columns d0... and m0..., in its
    order and up to its limit; and whether there were more."""
    dims = [f"d{i}" for i in range(len(plan.dimensions))]
    try:
        with rules.time_limit(FORMULA_SECONDS):
            out = [
                {**{d: row[d] for d in dims}, **{
                    f"m{i}": row[f"m{part}"] if isinstance(part, int) else _value(part, row)
                    for i, part in enumerate(plan.parts)
                }}
                for row in rows
            ]
    except rules.RuleTimeout:
        raise AppError(504, "dashboards.query_timeout") from None
    if plan.sorted_by is not None:
        at, descending = f"m{plan.sorted_by[0]}", plan.sorted_by[1]
        # both keep the database's order among equals; nothing comes last either way
        known = sorted((r for r in out if r[at] is not None), key=lambda r: r[at], reverse=descending)
        out = known + [r for r in out if r[at] is None]
    return out[:plan.query.limit], len(rows) > min(plan.query.limit, plan.limit)
