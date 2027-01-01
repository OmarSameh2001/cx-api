"""What a workflow's rules read (E3.3): the data they run on, and which `var`
paths may be written in them.

  q.<key>, q.<key>.<row>      answers, by field key, as the form's own rules
                              see them (forms.logic.answer_value)
  hidden.<name>               values from the signed prefilled link
  submission.id|score|status|attempt_number
                              the score is 0-100, or null: the form isn't
                              scored, or answers still wait for a grader
  requester.id|unit|role      the employee who sent it, all ids; null for a
                              customer, a public link and an anonymous form
  subject.id|unit             the employee and the unit it is about, ids
  unit.id|name|type           the unit it counts for: the subject's, else the
                              requester's
  fields.<name>               what the trigger worked out when it fired
  decisions.<node id>.outcome|by|comment
                              earlier approvals, tasks, form steps and
                              sub-workflows
  forms.<node id>.<key>, forms.<node id>.<key>.<row>
                              the answers of an earlier form step, read from
                              its response when a rule needs them (steps.py)
  rows.<node id>.<column>, rows.<node id>.<link column>.<column>
                              the row an earlier table action made, changed or
                              found, as it is now, and the row one of its links
                              names; "id" is a row's own id. Null without a row
  calendar                    the weekend and holidays of unit.id's calendar,
                              else the organisation's, read by
                              working_days_between and by no `var` path
"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Iterator, Optional

from sqlalchemy.orm import Session

from modules.calendars import service as calendars_service
from modules.forms import behaviour, logic
from modules.forms.service import as_answered
from modules.submissions import service as submissions_service
from modules.units import repository as units_repository

_PARTS = {
    "submission": ("id", "score", "status", "attempt_number"),
    "requester": ("id", "unit", "role"),
    "subject": ("id", "unit"),
    "unit": ("id", "name", "type"),
}
# the paths whose value is the id of a unit or a role
_IDS = {"requester.unit": "unit", "subject.unit": "unit", "unit.id": "unit", "requester.role": "role"}
_COMPARE = ("==", "!=", "in", "any_of", "all_of")
_MAX_ID = 2_147_483_647  # past this it is no row's (schemas.fields.RowId)
_FIELD = re.compile(r"fields\.([A-Za-z][A-Za-z0-9_]{0,39})")
_NODE = re.compile(r"[A-Za-z0-9_-]{1,40}")
_ROW = re.compile(
    r"rows\.([A-Za-z0-9_-]{1,40})\.([A-Za-z][A-Za-z0-9_]{0,39})(?:\.([A-Za-z][A-Za-z0-9_]{0,39}))?"
)
_DECISION = re.compile(r"decisions\.([A-Za-z0-9_-]{1,40})\.(?:outcome|by|comment)")


@dataclass(frozen=True)
class Ref:
    path: str  # as written in the rule
    root: str  # "q", "hidden", "fields", "decisions", "forms", "rows" or a key of _PARTS
    name: str  # the question's key, the field's name, the node's id...
    row: Optional[int] = None  # a grid's row or a ranking's place
    key: Optional[str] = None  # forms: the question's key. rows: the column's
    linked: Optional[str] = None  # rows: a column of the row that `key` links to


def parse_ref(path: str) -> Optional[Ref]:
    """What a path reads; None when it's nothing a workflow rule may read."""
    root, _, rest = path.partition(".")
    if root in _PARTS:
        return Ref(path, root, rest) if rest in _PARTS[root] else None
    if root in ("q", "hidden"):
        try:
            ref = logic.parse_ref(path)
        except ValueError:
            return None
        return Ref(path, ref.kind, ref.name, ref.row)
    if root == "forms":
        node_id, _, question = rest.partition(".")
        asked = parse_ref(f"q.{question}")
        return Ref(path, root, node_id, asked.row, asked.name) if asked and _NODE.fullmatch(node_id) else None
    if root == "rows":
        row = _ROW.fullmatch(path)
        return Ref(path, root, row.group(1), key=row.group(2), linked=row.group(3)) if row else None
    found = _FIELD.fullmatch(path) or _DECISION.fullmatch(path)
    return Ref(path, root, found.group(1)) if found else None


def paths(rule: Any) -> list[Optional[str]]:
    """Every `var` path of a valid rule, once each, in the order written.
    None stands for one that is computed, so nobody can say what it reads."""
    found: dict[Optional[str], None] = {}

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            (op, args), = node.items()
            args = args if isinstance(args, list) else [args]
            if op == "var":
                found[args[0] if isinstance(args[0], str) else None] = None
            walk(args)

    walk(rule)
    return list(found)


def with_links(rule: Any) -> Any:
    """The rule as it is evaluated: rows.<node>.<link>.<column> is looked for
    under "linked", since rows.<node>.<link> is the linked row's id, in which
    there is nothing to look for."""
    if isinstance(rule, list):
        return [with_links(item) for item in rule]
    if not isinstance(rule, dict):
        return rule
    (op, args), = rule.items()
    if op != "var":
        return {op: with_links(args)}
    path, *default = args if isinstance(args, list) else [args]
    ref = parse_ref(path) if isinstance(path, str) else None
    if ref is not None and ref.linked is not None:
        path = f"linked.{ref.name}.{ref.key}.{ref.linked}"
    return {op: [with_links(part) for part in (path, *default)]}


def _operations(rule: Any) -> Iterator[tuple[str, list[Any]]]:
    """Every operation of a valid rule with its arguments, however deep."""
    waiting = [rule]
    while waiting:
        node = waiting.pop()
        if isinstance(node, list):
            waiting += node
        elif isinstance(node, dict):
            (op, args), = node.items()
            args = args if isinstance(args, list) else [args]
            waiting += args
            yield op, args


def _id_kinds(args: list[Any]) -> set[str]:
    """What the arguments read an id of: "unit", "role", both or neither."""
    return {_IDS[path] for arg in args if isinstance(arg, dict) and "var" in arg for path in paths(arg) if path in _IDS}


def compared_ids(rule: Any) -> Iterator[tuple[str, int]]:
    """The units and roles a valid rule compares with, as ("unit", id): the
    numbers written next to a path that reads one, alone or in a list."""
    for op, args in _operations(rule):
        if op in _COMPARE:
            written = [value for arg in args for value in (arg if isinstance(arg, list) else [arg])]
            ids = [v for v in written if type(v) is int and 0 < v <= _MAX_ID]
            yield from ((kind, value) for kind in _id_kinds(args) for value in ids)


def ids_not_chosen(rule: Any) -> set[str]:
    """What a rule compares with nobody yet, "unit" or "role": the editor
    writes 0 until one is chosen, which no unit or role is."""
    return {
        kind for op, args in _operations(rule) if op in ("==", "!=")
        if any(arg is None or (type(arg) in (int, float) and arg == 0) for arg in args) for kind in _id_kinds(args)
    }


def has_date_not_chosen(rule: Any) -> bool:
    """It counts days from or to a date that isn't set, so it is always null."""
    return any(op in ("days_between", "working_days_between") and None in args for op, args in _operations(rule))


def is_anonymous(submission: Any) -> bool:
    """Who sent it must not be told: answered anonymously, or the form is
    anonymous now (as the audit log treats it)."""
    return submissions_service.is_anonymous_now(submission)


# why a run stopped, where that tells of the sender: that they have no manager...
_ABOUT_PEOPLE = frozenset({"no_approver", "no_assignee", "requester_unavailable"})
# ...or of what is in a data table: that it has several such rows, or not the
# one linked to. All that can go wrong with a row: one left out would say that
# it isn't one of the others
ABOUT_ROWS = frozenset({"row_ambiguous", "row_link_missing", "row_value_invalid", "row_value_missing"})


def hides_sender(*, anonymous: bool, requester_id: Optional[int]) -> bool:
    """The response was sent before its form was made anonymous, so its workflow
    went by who sent it: where it got to and whom it asked could say who."""
    return anonymous and requester_id is not None


def told_error(
    code: str, *, anonymous: bool, requester_id: Optional[int], reads_table: bool = False
) -> str:
    """Why a run stopped, as whoever looks after the workflows may know it: not
    that it found nobody by a sender who isn't told, nor that an answer was no
    date, nor what rows a data table has, unless they read that one (`reads_table`)."""
    if code == "wait_date_invalid":
        return "rule_failed"
    if code in ABOUT_ROWS and not reads_table:
        return "table_step_failed"
    hidden = code in _ABOUT_PEOPLE and hides_sender(anonymous=anonymous, requester_id=requester_id)
    return "not_told" if hidden else code


def by_day(at: Optional[datetime]) -> Optional[datetime]:
    """Only the day of a moment that could be matched with a response sent then."""
    return at.replace(hour=0, minute=0, second=0, microsecond=0) if at is not None else None


def reads_other_answers(node: dict[str, Any], *, child: bool, tables: bool = True) -> bool:
    """A condition node (as stored) goes by more than the response its run is
    about: the answers of a form step, a row of a data table or, in a run that
    another workflow started, what that gave it. Without `tables`, rows don't count."""
    branches = (node.get("config") or {}).get("branches") or []
    roots = tuple(["forms.", *(["rows."] if tables else []), *(["fields."] if child else [])])
    return any(path is None or path.startswith(roots) for branch in branches for path in paths(branch.get("when")))


def answers_of(submission: Any) -> dict[str, Any]:
    """Its answers by question key, as rules see them."""
    return read_answers(as_answered(submission).fields, submission.answers or {})


def read_answers(fields: Iterable[Any], answers: dict[str, Any]) -> dict[str, Any]:
    """These answers by question id, by key and as rules see them."""
    return {f.key: logic.answer_value(f, answers.get(str(f.id))) for f in fields if f.key}


def _score(submission: Any) -> Optional[float]:
    """None while it means nothing: an unscored form stores 0, and one with
    answers left to grade a part of the score. "Below 3" must not hold for them."""
    if not submissions_service.has_score(submission):
        return None
    scores = submission.scores or {}
    if scores.get("pending") and not scores.get("overridden"):
        return None
    return submission.score


def unit_of(db: Session, submission: Any, organisation_id: int) -> Optional[Any]:
    """The unit the response counts for, which is also whose business calendar
    its workflow goes by (E4.2a). counted_unit falls back to the respondent's
    own unit, which on a small unit says who answered: an anonymous response,
    or one retention has anonymised, only has its subject's (as results:
    repository.shown_unit)."""
    hidden = is_anonymous(submission) or getattr(submission, "anonymised_at", None) is not None
    unit_id = submission.subject_unit_id if hidden else submissions_service.counted_unit(db, submission)
    unit = units_repository.get_unit(db, unit_id) if unit_id is not None else None
    return unit if unit is not None and unit.organisation_id == organisation_id else None


def build(
    db: Session, submission: Any, *, organisation_id: int,
    fields: Optional[dict[str, Any]] = None, decisions: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """The data for one submission. The caller has checked that it belongs to
    the organisation."""
    requester = None if is_anonymous(submission) else submission.employee
    unit = unit_of(db, submission, organisation_id)
    return {
        "q": answers_of(submission),
        "hidden": dict(submission.hidden_fields or {}),
        "submission": {
            "id": submission.id,
            "score": _score(submission),
            "status": submission.status,
            "attempt_number": submission.attempt_number,
        },
        "requester": {
            "id": requester.id if requester else None,
            "unit": requester.unit_id if requester else None,
            "role": requester.role_id if requester else None,
        },
        "subject": {"id": submission.subject_employee_id, "unit": submission.subject_unit_id},
        "unit": {
            "id": unit.id if unit else None,
            "name": unit.name if unit else None,
            "type": unit.type if unit else None,
        },
        "fields": dict(fields or {}),
        "decisions": dict(decisions or {}),
        "calendar": calendars_service.rule_data(
            calendars_service.for_unit(db, organisation_id, unit.id if unit else None)
        ),
    }
