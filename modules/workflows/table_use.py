"""What a workflow does with data tables, read from its document (E4.3): which
columns it names, and whether what it puts in one can fit. Used before
publishing (checks.py) and before somebody changes a table
(data_tables.service.column_users)."""

from collections import defaultdict
from dataclasses import dataclass, field as dataclass_field
from typing import Any, Iterator, Optional

from modules.data_tables import values
from modules.forms import logic
from modules.forms.dto import GRID_TYPES

from . import context

ACTIONS = ("table.insert_row", "table.update_row", "table.upsert_row", "table.find_row")
WRITES = frozenset(ACTIONS) - {"table.find_row"}
ADDS = frozenset({"table.insert_row", "table.upsert_row"})


# --- which columns -----------------------------------------------------------------


@dataclass
class Use:
    """What a document does with one table."""
    columns: set[str] = dataclass_field(default_factory=set)
    # the columns each step that can add a row fills
    adds: list[set[str]] = dataclass_field(default_factory=list)


def _runs(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The settings of its table steps, by node, as stored."""
    found = {}
    for node in document.get("nodes") or []:
        run = (node.get("config") or {}).get("run") if node.get("type") == "action" else None
        if run and run.get("action") in ACTIONS and run.get("table_id") is not None:
            found[node["id"]] = run
    return found


def _paths(part: Any) -> Iterator[str]:
    """Every string that could be a rows.* path. Looser than the rules
    themselves: a text that reads like one only has somebody asked once more."""
    if isinstance(part, str):
        if part.startswith("rows."):
            yield part
    elif isinstance(part, dict):
        for value in part.values():
            yield from _paths(value)
    elif isinstance(part, list):
        for value in part:
            yield from _paths(value)


def table_ids(document: dict[str, Any]) -> set[int]:
    return {run["table_id"] for run in _runs(document).values()}


def uses(document: dict[str, Any], definitions: dict[int, dict[str, Any]]) -> dict[int, Use]:
    """By table. `definitions` are those of the tables its steps name, which
    say where a link leads."""
    found: dict[int, Use] = defaultdict(Use)
    runs = _runs(document)
    for run in runs.values():
        use, filled = found[run["table_id"]], set(run.get("values") or {})
        matched = (run.get("match") or {}).get("column")
        if matched not in (None, "id"):
            filled.add(matched)
        use.columns |= filled
        if run["action"] in ADDS:
            use.adds.append(filled)
    for path in _paths(document) if runs else ():
        ref = context.parse_ref(path)
        if ref is None or ref.name not in runs or ref.key == "id":
            continue
        table_id = runs[ref.name]["table_id"]
        found[table_id].columns.add(ref.key)
        column = column_of(definitions.get(table_id), ref.key)
        if ref.linked not in (None, "id") and column is not None and column["type"] == "link":
            found[column["table_id"]].columns.add(ref.linked)
    return dict(found)


def column_of(definition: Optional[dict[str, Any]], key: str) -> Optional[dict[str, Any]]:
    """A column as stored; "id" is the row's own, which a link holds."""
    if key == "id":
        return {"key": "id", "type": "link", "required": False}
    return next((c for c in (definition or {}).get("columns", ()) if c["key"] == key), None)


# --- whether a value fits --------------------------------------------------------------

_NUMBER_PATHS = {"submission.id", "submission.score", "submission.attempt_number"}
_TEXT_PATHS = {"submission.status", "unit.name", "unit.type"}
_BOOLEAN = {"and", "or", "not", "==", "!=", "<", "<=", ">", ">=", "in", "any_of", "all_of", "empty"}
_NUMBER = {"+", "-", "*", "/", "%", "abs", "round", "min", "max", "sum", "avg", "length", "days_between",
           "working_days_between"}


def answer_kind(question: dict[str, Any], row: Optional[int]) -> Optional[str]:
    """What an answer is to a rule (forms.logic.answer_value), as a column's
    type; "list" fits none but text. None: nobody can say."""
    type_, config = question.get("type"), question.get("config") or {}
    if type_ in logic.NUMBER_TYPES:
        return "number"
    if type_ in ("boolean", "file"):
        return "boolean"
    if type_ == "date":
        whole = config.get("include_year", True) and not config.get("include_time")
        return "date" if whole else "text"
    if type_ in logic.TEXT_TYPES:
        return "text"
    if type_ == "image_choice":
        return "list" if config.get("multiple") else "text"
    if type_ == "ranking" or type_ in GRID_TYPES:
        return "text" if row is not None and type_ != "checkbox_grid" else "list"
    return "list" if type_ == "multi_choice" else None


@dataclass
class Known:
    """What a check knows of what rules read."""
    questions: dict[str, dict]
    form_steps: dict[str, dict[str, dict]]  # by node, then by key
    fields: dict[str, Any]  # the trigger's own rules
    rows: dict[str, dict[str, Any]]  # by node: its table's definition
    linked: dict[int, dict[str, Any]]  # the definitions links lead to


def _path_kind(path: str, known: Known) -> Optional[str]:
    ref = context.parse_ref(path)
    if ref is None:
        return None
    if ref.root in ("q", "forms"):
        asked = known.questions if ref.root == "q" else known.form_steps.get(ref.name, {})
        question = asked.get(ref.name if ref.root == "q" else ref.key)
        return answer_kind(question, ref.row) if question is not None else None
    if ref.root == "fields":
        # a trigger's rule can't read fields, so this goes no deeper
        rule = known.fields.get(ref.name)
        return kind(rule, known) if rule is not None else None
    if ref.root == "rows":
        column = column_of(known.rows.get(ref.name), ref.key)
        if ref.linked is not None and column is not None:
            column = column_of(known.linked.get(column.get("table_id")), ref.linked)
        return column["type"] if column is not None else None
    if ref.root in ("requester", "subject") or path in _NUMBER_PATHS or path == "unit.id":
        return "number"
    if ref.root == "decisions":
        return "number" if path.endswith(".by") else "text"
    return "text" if path in _TEXT_PATHS else None


def kind(rule: Any, known: Known) -> Optional[str]:
    """The type of column that what a rule gives would fit, None when that
    depends on the answers."""
    if isinstance(rule, list):
        return "list"
    if not isinstance(rule, dict):
        return None
    (op, args), = rule.items()
    if op == "var":
        args = args if isinstance(args, list) else [args]
        return _path_kind(args[0], known) if len(args) == 1 and isinstance(args[0], str) else None
    return "boolean" if op in _BOOLEAN else "number" if op in _NUMBER else "text" if op == "lower" else None


def fits(rule: Any, column: dict[str, Any], known: Known) -> bool:
    """False when it is sure to be refused: nothing is converted, except that a
    text column takes anything as it reads in a message."""
    if column["type"] == "text" or rule is None or rule == "":
        return True
    if not isinstance(rule, (dict, list)):
        try:
            values.stored(column["type"], rule)
            return True
        except values.Invalid:
            return False
    found = kind(rule, known)
    # a row's id is a number too, but a number somebody typed is no row's id
    return found in (None, column["type"]) or (found, column["type"]) == ("link", "number")
