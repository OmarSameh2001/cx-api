"""A query (query/1.x) as one SQL statement (T3.8.4).

Three layers:
- `r`: one row per finished response of the form that counts, in the caller's
  organisation and units. Nothing outside it can be read by the rest.
- `x`: one labelled column per dimension and measure (d0, m0...), with each
  question's answers joined to `r`, and the query's filters.
- the outer query groups `x` by its dimensions.

Every value from the request is a bound parameter. Fields are looked up in the
source's list (sources.py) and never written into the SQL by the name the
request gives. Checking a query is compiling it, so what is saved can run.
"""

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Optional, Sequence, Union

from sqlalchemy import (
    Date, DateTime, Float, Integer, Text, and_, case, cast, exists, false, func, literal_column, not_, or_, select, true,
)
from sqlalchemy.orm import aliased, with_loader_criteria
from sqlalchemy.sql import Select

from common.errors import AppError
from modules.employees.model import Employee
from modules.forms.logic import OTHER
from modules.forms.model import Form
from modules.results.model import SubmissionValue
from modules.results.repository import FINISHED, final_score, person, shown_unit, submission_conditions
from modules.schemas.dto import Query
from modules.submissions.answer_rules import MAX_NUMBER
from modules.submissions.model import Submission
from modules.units.model import Unit

from .calculated import Plan
from .sources import SourceField

_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_FLIPPED = {"<": ">", "<=": ">=", ">": "<", ">=": "<="}
_IDS = ("unit", "branch", "employee")


@dataclass(frozen=True)
class Scope:
    """Whose responses may be read, and how they are counted. From the token
    and the form, never from the request (unit_ids: the caller's units, which
    a filter may only narrow; None: every unit)."""
    organisation_id: int
    form_id: int
    unit_ids: Optional[Sequence[int]] = None
    attempt_policy: str = "all"
    timezone: str = "UTC"


@dataclass
class _Joins:
    clause: Any
    answers: dict[str, Any] = field(default_factory=dict)
    branch: Any = None


def _unsupported(path: str) -> AppError:
    return AppError(422, "dashboards.filter_unsupported", path=path)


def _is_true(condition):
    """A rule's condition is true or false: null is false."""
    return func.coalesce(condition, false())


def literal(f: SourceField, value: Any, path: str) -> Any:
    """A value a field can be compared with, or a 422."""
    number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if f.type == "number" and number:
        try:
            return float(value)
        except OverflowError:
            pass
    elif f.type in _IDS and number and isinstance(value, int) and abs(value) < 2**63:
        return value
    elif f.type == "boolean" and isinstance(value, bool):
        return value
    elif f.type in ("choice", "status", "text") and isinstance(value, str):
        return value
    elif f.type == "date" and isinstance(value, str) and _DAY.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise _unsupported(path)


def literals(f: SourceField, values: Sequence[Any], path: str) -> list[Any]:
    return [literal(f, value, f"{path}[{i}]") for i, value in enumerate(values)]


class _Compiler:
    collation = "C"  # by code point, as the engine

    def __init__(self, fields: dict[str, SourceField], scope: Scope, responses):
        self.fields, self.scope, self.r = fields, scope, responses.c
        self.joins = _Joins(responses)
        self.count = 0

    def _name(self, prefix: str) -> str:
        self.count += 1
        return f"{prefix}{self.count}"

    # --- what a field reads ---------------------------------------------------

    def _answer(self, f: SourceField):
        """The response's answer to a question, joined once per question."""
        if f.key not in self.joins.answers:
            row = SubmissionValue.__table__.alias(self._name("a"))
            self.joins.clause = self.joins.clause.outerjoin(row, and_(
                row.c.submission_id == self.r.id, row.c.question_key == f.key,
                # a key may have been a written question's before
                row.c.question_type == f.question_type,
                row.c.organisation_id == self.scope.organisation_id, row.c.form_id == self.scope.form_id,
            ))
            self.joins.answers[f.key] = row
        return self.joins.answers[f.key].c

    def _branch(self):
        if self.joins.branch is None:
            row = Unit.__table__.alias("branch")
            self.joins.clause = self.joins.clause.outerjoin(row, and_(
                row.c.id == self.r.unit_id, row.c.organisation_id == self.scope.organisation_id,
                row.c.type == "branch",
            ))
            self.joins.branch = row
        return self.joins.branch.c.id

    @staticmethod
    def _offered(text, f: SourceField):
        """An option as it is, and any other text as OTHER: what somebody
        typed never leaves the database, nor can a filter ask about it."""
        if f.question_type == "lookup":
            return text  # a code, never typed
        return case((text.is_(None), None), (text.in_(sorted(f.offered)), text), else_=OTHER)

    @staticmethod
    def _picked(answer):
        """The options picked, one row each. A picture question that took one
        answer before it took several has some stored as text."""
        return func.jsonb_array_elements_text(case(
            (func.jsonb_typeof(answer.value_json) == "array", answer.value_json),
            (answer.value_text.is_not(None), func.jsonb_build_array(answer.value_text)),
            else_=literal_column("'[]'::jsonb"),
        )).table_valued("value")

    def _day(self, f: SourceField):
        if f.name == "submitted_at":
            return cast(func.timezone(self.scope.timezone, self.r.submitted_at), Date)
        answer = self._answer(f)
        # a date with a time is kept as text. Its month's first day plus the
        # days after it: a date that doesn't exist can't fail the query
        text = answer.value_text
        month = cast(func.concat(func.left(text, 7), "-01"), Date)
        return func.coalesce(answer.value_date, case((
            text.op("~")("^[1-9][0-9]{3}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])T"),
            month + cast(func.substr(text, 9, 2), Integer) - 1,
        )), type_=Date)

    def _value(self, f: SourceField):
        """The field of one response; null without one. Not for `multiple`."""
        if f.type == "date":
            return self._day(f)
        if f.name == "unit":
            return self.r.unit_id
        if f.name == "branch":
            return self._branch()
        if f.name == "employee":
            return self.r.employee_id
        if f.name == "status":
            return self.r.status
        if f.name == "score":
            return self.r.score
        if f.name == "decision_hours":
            return self.r.decision_hours
        answer = self._answer(f)
        if f.type == "boolean":
            return answer.value_bool
        if f.type == "number":
            # a scale's "na" is text, so not a number
            return case((func.abs(answer.value_number) <= MAX_NUMBER, answer.value_number))
        return self._offered(answer.value_text, f)

    def _answered(self, f: SourceField):
        # an unanswered question has no row
        return self._answer(f).id.is_not(None) if f.key is not None else self._value(f).is_not(None)

    def _is_null(self, f: SourceField):
        """The rule engine's null. Retention keeps an answer's row when it
        takes the text typed in it out, so the row alone says nothing."""
        if f.key is None or f.multiple:
            return not_(self._answered(f))
        a = self._answer(f)
        return and_(*(c.is_(None) for c in (a.value_text, a.value_number, a.value_bool, a.value_date)))

    # --- dimensions and measures ----------------------------------------------

    def field(self, name: str, path: str) -> SourceField:
        found = self.fields.get(name)
        if found is None:
            raise AppError(422, "dashboards.unknown_field", path=path)
        return found

    def dimension(self, d, path: str):
        f = self.field(d.field, path)
        if not f.dimension:
            raise AppError(422, "dashboards.not_a_dimension", path=path)
        if d.bucket is not None and f.type != "date":
            raise AppError(422, "dashboards.bucket_not_date", path=path)
        if f.multiple:
            # each option once, so two typed texts don't count one response twice
            items = self._picked(self._answer(f)).alias(self._name("i"))
            picks = (
                select(self._offered(items.c.value, f).label("value")).select_from(items).distinct()
                .lateral(self._name("p"))
            )
            self.joins.clause = self.joins.clause.outerjoin(picks, true())
            return picks.c.value
        value = self._value(f)
        if f.type == "date" and d.bucket not in (None, "day"):
            return cast(func.date_trunc(d.bucket, cast(value, DateTime)), Date)
        return value

    def measure(self, m, path: str):
        """The column a measure is worked out from; None to count the rows.
        An input of a calculated measure may be of some of the rows only."""
        only = getattr(m, "filters", None)
        kept = None if only is None else self.condition(only, f"{path}.filters")
        if m.field is None:
            return None if kept is None else case((kept, 1))
        f = self.field(m.field, path)
        if m.agg == "count":
            value = case((self._answered(f), 1))
        elif not f.measure:
            raise AppError(422, "dashboards.not_a_measure", path=path)
        else:
            value = self._value(f)
        return value if kept is None else case((kept, value))

    # --- filters ----------------------------------------------------------------

    def any_of(self, f: SourceField, values: list[Any]):
        """The field, or one of its several values, is one of these."""
        if not values:
            return false()
        if f.multiple:
            items = self._picked(self._answer(f)).alias(self._name("i"))
            return exists(select(1).select_from(items).where(self._offered(items.c.value, f).in_(values)))
        return _is_true(self._value(f).in_(values))

    def _var(self, node: Any, path: str) -> Optional[SourceField]:
        """The field {"var": "<field>"} names; None for a literal."""
        if not isinstance(node, dict):
            return None
        name = node.get("var")
        name = name[0] if isinstance(name, list) and len(name) == 1 else name
        if not isinstance(name, str):
            raise _unsupported(path)
        return self.field(name, path)

    def condition(self, node: Any, path: str):
        """A rule as SQL that is true or false, never null (T3.8.3). The same
        answers as the rule engine for the rules it takes."""
        if not isinstance(node, dict):
            raise _unsupported(path)
        [(op, raw)] = node.items()
        args = raw if isinstance(raw, list) else [raw]
        paths = [f"{path}.{op}[{i}]" for i in range(len(args))]
        if op in ("and", "or"):
            return (and_ if op == "and" else or_)(*(self.condition(a, p) for a, p in zip(args, paths)))
        if op == "not":
            return not_(self.condition(args[0], paths[0]))
        if op == "empty":
            f = self._var(args[0], paths[0])
            if f is None:
                raise _unsupported(paths[0])
            return self._is_null(f)
        if op in ("in", "any_of"):
            f = self._var(args[0], paths[0])
            if f is None:
                raise _unsupported(paths[0])
            if not isinstance(args[1], list) or (op == "in" and f.multiple):
                raise _unsupported(paths[1])
            values = [
                literal(f, v, f"{paths[1]}[{i}]") for i, v in enumerate(args[1]) if v is not None
            ]
            found = self.any_of(f, values)
            # null is in a list that has null; any_of never holds for no answer
            return or_(found, self._is_null(f)) if op == "in" and None in args[1] else found
        if op in ("==", "!=", *_FLIPPED):
            return self._comparison(op, args, paths, path)
        raise _unsupported(path)

    def _comparison(self, op: str, args: list[Any], paths: list[str], path: str):
        if len(args) != 2:
            raise _unsupported(path)
        left, right = (self._var(a, p) for a, p in zip(args, paths))
        if (left is None) == (right is None):
            raise _unsupported(path)
        f, value, at = (left, args[1], paths[1]) if left is not None else (right, args[0], paths[0])
        if op in ("==", "!="):
            if value is None:
                same = self._is_null(f)
            elif f.multiple:
                raise _unsupported(path)
            else:
                same = _is_true(self._value(f) == literal(f, value, at))
            return same if op == "==" else not_(same)
        if f.multiple or f.type == "boolean":
            raise _unsupported(path)
        value, column = literal(f, value, at), self._value(f)
        if isinstance(value, str):
            column = cast(column, Text).collate(self.collation)
        op = op if left is not None else _FLIPPED[op]
        return _is_true({"<": column < value, "<=": column <= value, ">": column > value, ">=": column >= value}[op])


def _responses(scope: Scope, conditions: Sequence[Any]):
    """The layer everything else reads: `r`. The caller's own limit tests the
    unit a response counts under; all they ask for sees only `unit_id`."""
    organisation_id, form_id = scope.organisation_id, scope.form_id
    # as results: a finished response without it is dated by its start
    sent = func.coalesce(Submission.submitted_at, Submission.started_at)
    # clock hours to the decision; null while undecided or if it would be negative
    decided = and_(Submission.review_status.in_(("approved", "rejected")), Submission.reviewed_at >= sent)
    return select(
        Submission.id.label("id"),
        shown_unit().label("unit_id"),
        sent.label("submitted_at"),
        Submission.status.label("status"),
        Submission.subject_employee_id.label("employee_id"),
        case((final_score(), Submission.score)).label("score"),
        case((decided, func.extract("epoch", Submission.reviewed_at - sent) / 3600.0)).label("decision_hours"),
        func.coalesce(person(), func.concat("s", Submission.id)).label("person"),
    ).where(
        Submission.organisation_id == organisation_id,
        Submission.form_id == form_id,
        Submission.status.in_(FINISHED),
        *submission_conditions(unit_ids=scope.unit_ids, attempt_policy=scope.attempt_policy),
        *conditions,
    ).subquery("r")


def _every_table(scope: Scope) -> list:
    """What others share with us (the counted unit, which attempt counts,
    whether the form is anonymous) has subqueries of its own that rely on ids. These options add the
    organisation to each of them, so that no table is read without it."""
    organisation_id, form_id = scope.organisation_id, scope.form_id
    return [
        with_loader_criteria(Submission, and_(
            Submission.organisation_id == organisation_id, Submission.form_id == form_id,
        )),
        with_loader_criteria(SubmissionValue, and_(
            SubmissionValue.organisation_id == organisation_id, SubmissionValue.form_id == form_id,
        )),
        with_loader_criteria(Form, and_(Form.organisation_id == organisation_id, Form.id == form_id)),
        with_loader_criteria(Employee, Employee.organisation_id == organisation_id, include_aliases=True),
    ]


def _aggregate(agg: str, column):
    if column is None:
        return func.count()
    return {"count": func.count, "sum": func.sum, "avg": func.avg, "min": func.min, "max": func.max}[agg](column)


def is_at(column: Any, value: Any) -> Any:
    """A dimension's column has the value of one mark of the chart."""
    return column.is_(None) if value is None else column == value


def behind(x: Any, inputs: dict[str, Any], at: dict[str, Any]) -> list[Any]:
    """The rows of `x` that one mark of a chart counts: at these values of its
    dimensions (`at`, by column), with something for one of its measures."""
    where = [is_at(x.c[name], value) for name, value in at.items()]
    if all(column is not None for column in inputs.values()):
        where.append(or_(*(x.c[name].is_not(None) for name in inputs)))
    return where


def compile_query(
    query: Union[Query, Plan], fields: dict[str, SourceField], scope: Scope, *,
    filters: Sequence[tuple[SourceField, list[Any]]] = (), conditions: Sequence[Any] = (), path: str = "query",
    at: Optional[dict[str, Any]] = None,
) -> Select:
    """The statement for `query`, whose rows have a column d0, d1... per
    dimension and m0, m1... per measure, and one row past the limit.
    `filters`: the global filters that apply, each a field and the values
    (from `literals`) it must be one of;
    `conditions`: more conditions on Submission. 422 for a query the source
    can't answer.
    With `at` (a value per column d0...), the ids of the responses behind that
    mark instead, the latest first."""
    c = _Compiler(fields, scope, _responses(scope, conditions))
    keys = [d.field for d in query.dimensions] + [m.name for m in query.measures]
    if len(set(keys)) != len(keys):
        # a row holds each column under its key
        raise AppError(422, "dashboards.duplicate_column", path=path)

    dims = {
        f"d{i}": c.dimension(d, f"{path}.dimensions[{i}]") for i, d in enumerate(query.dimensions)
    }
    inputs = {f"m{i}": c.measure(m, f"{path}.measures[{i}]") for i, m in enumerate(query.measures)}
    where = [c.any_of(f, values) for f, values in filters]
    if query.filters is not None:
        where.append(c.condition(query.filters, f"{path}.filters"))
    # with "average" a person's score is the mean of their attempts' (T2.11.15)
    by_person = [] if at is not None else [
        f"m{i}" for i, m in enumerate(query.measures)
        if scope.attempt_policy == "average" and m.agg == "avg" and m.field == "score"
    ]
    x = select(
        c.r.id.label("id"), c.r.person.label("person"),
        *(column.label(name) for name, column in {**dims, **inputs}.items() if column is not None),
    ).select_from(c.joins.clause).where(*where).subquery("x")
    if at is not None:
        return (
            select(x.c.id).distinct().select_from(aliased(Submission, x)).options(*_every_table(scope))
            .where(*behind(x, inputs, at)).order_by(x.c.id.desc()).limit(query.limit + 1)
        )
    if by_person:
        # each over its own rows: an input of a calculated measure may have fewer
        x = select(x, *(
            func.count(x.c[name]).over(partition_by=[x.c.person, *(x.c[d] for d in dims)]).label(f"attempts_{name}")
            for name in by_person
        )).subquery("y")

    def measured(name: str, agg: str):
        column = x.c[name] if inputs[name] is not None else None
        if name in by_person:
            share = 1 / cast(func.nullif(x.c[f"attempts_{name}"], 0), Float)
            scored = column.is_not(None)
            return func.sum(column * share).filter(scored) / func.sum(share).filter(scored)
        return _aggregate(agg, column)

    groups = {d.field: x.c[f"d{i}"].label(f"d{i}") for i, d in enumerate(query.dimensions)}
    measures = {m.name: measured(f"m{i}", m.agg).label(f"m{i}") for i, m in enumerate(query.measures)}
    columns = {**groups, **measures}
    order = [
        (columns[s.by].desc() if s.direction == "desc" else columns[s.by].asc()).nulls_last() for s in query.sort
    ]
    asked = {s.by for s in query.sort}
    order += [column.asc().nulls_last() for name, column in groups.items() if name not in asked]
    # selected from as an entity: only then do the options reach the subqueries
    stmt = select(*columns.values()).select_from(aliased(Submission, x)).options(*_every_table(scope))
    if groups:
        stmt = stmt.group_by(*(x.c[d] for d in dims))
    return stmt.order_by(*order).limit(query.limit + 1)
