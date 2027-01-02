"""A file or a JSON document as columns and rows (T4.6.3, T4.6.4).

Every column gets one type, the narrowest that all its values fit: number,
boolean, date, datetime or text. A date is only read from the ISO form, and a
number never from one with leading zeros: "0501" is a phone number, and 03/04
is a day in March or in April.
"""

import csv
import hashlib
import io
import json
import re
from datetime import date, datetime, timezone
from typing import Any, Callable, Iterable, NamedTuple, Optional, Sequence

from common.errors import AppError
from config import DatasetsEnv as Env
from modules.imports import service as imports

MAX_COLUMNS = 100
MAX_TEXT = 500
MAX_NUMBER = 1e15
MAX_DEPTH = 5
# cells with a value, and their text in all: each takes far more memory than in the file
MAX_CELLS = 500_000
MAX_CHARACTERS = 10_000_000
MAX_NAME = 120

_PLAIN = re.compile(r"[a-z][a-z0-9_]{0,39}")
_NUMBER = re.compile(r"-?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d{1,3})?")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_MOMENT = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})?")
_BOOLEANS = {"yes": True, "true": True, "no": False, "false": False}


class Parsed(NamedTuple):
    columns: list[dict[str, str]]  # {"key", "name", "type"}
    rows: list[dict[str, Any]]  # by key


def key_of(name: str) -> str:
    """What queries call a column. Always the same for the same name, whatever
    other columns there are, so charts survive a refresh."""
    if _PLAIN.fullmatch(name):
        return name
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:24]
    return f"c_{slug}_{hashlib.sha256(name.encode('utf-8')).hexdigest()[:10]}".replace("__", "_")


# --- types -------------------------------------------------------------------------


def _number(value: Any) -> Any:
    if isinstance(value, str) and _NUMBER.fullmatch(value) and len(value) <= 40:
        value = float(value) if any(c in value for c in ".eE") else int(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) <= MAX_NUMBER:
        return value
    raise ValueError


def _boolean(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in _BOOLEANS:
        return _BOOLEANS[value.lower()]
    raise ValueError


def _date(value: Any) -> str:
    """A time without a zone is somebody's own clock: only its day is sure."""
    if isinstance(value, str):
        if _DATE.fullmatch(value):
            return date.fromisoformat(value).isoformat()
        if (found := _MOMENT.fullmatch(value)) and not found[3]:
            return datetime.fromisoformat(value).date().isoformat()
    raise ValueError


def _datetime(value: Any) -> str:
    if isinstance(value, str) and (found := _MOMENT.fullmatch(value)) and found[3]:
        try:
            return datetime.fromisoformat(value).astimezone(timezone.utc).isoformat()
        except OverflowError:
            pass
    raise ValueError


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)[:MAX_TEXT]


_TYPES: tuple[tuple[str, Callable[[Any], Any]], ...] = (
    ("number", _number), ("boolean", _boolean), ("date", _date), ("datetime", _datetime),
)


def _typed(values: list[Any]) -> tuple[str, list[Any]]:
    """The column's type and its values as they are stored; None: no value."""
    if any(v is not None for v in values):
        for name, read in _TYPES:
            try:
                return name, [None if v is None else read(v) for v in values]
            except ValueError:
                continue
    return "text", [None if v is None else _text(v) for v in values]


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        # what Postgres can't keep
        value = value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8").strip()
        return value or None
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        return None
    return value


def build(names: Sequence[str], rows: Sequence[dict[str, Any]]) -> Parsed:
    """From rows by column name."""
    if not rows or not names:
        raise AppError(422, "datasets.empty")
    if len(names) > MAX_COLUMNS:
        raise AppError(422, "datasets.too_many_columns", max=MAX_COLUMNS)
    if sum(map(len, rows)) > MAX_CELLS:
        raise AppError(422, "datasets.too_much")
    columns: list[dict[str, str]] = []
    out: list[dict[str, Any]] = [{} for _ in rows]
    for name in names:
        key = key_of(name)
        type_, values = _typed([_clean(row.get(name)) for row in rows])
        columns.append({"key": key, "name": name[:MAX_NAME], "type": type_})
        for row, value in zip(out, values):
            if value is not None:
                row[key] = value
    return Parsed(columns, out)


# --- Excel and CSV -----------------------------------------------------------------


def _header(cells: Iterable[Any]) -> list[Optional[str]]:
    names = [None if c is None else (" ".join(str(c).replace("\x00", "").split())[:MAX_NAME] or None) for c in cells]
    seen: set[str] = set()
    for name in names:
        if name is not None and name in seen:
            raise AppError(422, "datasets.duplicate_column", column=name)
        seen |= {name} if name is not None else set()
    return names


def _workbook(data: bytes) -> Parsed:
    from openpyxl import load_workbook

    imports.ensure_unpacks_small(data)
    try:
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        try:
            sheet = book["data"] if "data" in book.sheetnames else book.worksheets[0]
            names = [n for n in _header(next(sheet.iter_rows(values_only=True, max_col=imports.MAX_COLUMNS_READ), ())) if n is not None]
        finally:
            book.close()
    except AppError:
        raise
    except Exception:  # openpyxl raises many kinds for a file that isn't a workbook
        raise AppError(422, "datasets.unreadable_file") from None
    if len(names) > MAX_COLUMNS:
        raise AppError(422, "datasets.too_many_columns", max=MAX_COLUMNS)
    rows, _ = imports.read_columns(
        [imports.Column(n) for n in names], data, header_key=lambda v: _header([v])[0], max_rows=Env.DATASETS_MAX_ROWS,
        max_cells=MAX_CELLS, max_characters=MAX_CHARACTERS,
    )
    return build(names, [row.values for row in rows])


def _csv(data: bytes) -> Parsed:
    for encoding in ("utf-8-sig", "cp1256"):  # what Excel writes here, in Arabic too
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise AppError(422, "datasets.unreadable_file")
    first = text.split("\n", 1)[0]
    delimiter = max(",;\t", key=first.count)
    try:
        lines = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
        names = _header(next(lines, ()))
        rows = []
        for line in lines:
            row = {n: c.strip() for n, c in zip(names, line) if n is not None and c.strip()}
            if row:
                rows.append(row)
            if len(rows) > Env.DATASETS_MAX_ROWS:
                raise AppError(422, "datasets.too_many_rows", max=Env.DATASETS_MAX_ROWS)
    except csv.Error:
        raise AppError(422, "datasets.unreadable_file") from None
    return build([n for n in names if n is not None], rows)


# --- JSON --------------------------------------------------------------------------


def _flat(value: dict[str, Any], out: dict[str, Any], before: str = "", depth: int = 1) -> dict[str, Any]:
    """{"a": {"b": 1}} as {"a.b": 1}. A list of plain values is one text; a
    list of objects has no place in a row and is left out."""
    for key, item in value.items():
        name = f"{before}{' '.join(key.replace(chr(0), '').split())}"[:MAX_NAME]
        if isinstance(item, dict):
            if depth < MAX_DEPTH:
                _flat(item, out, f"{name}.", depth + 1)
        elif isinstance(item, list):
            if item and not any(isinstance(i, (dict, list)) for i in item):
                out.setdefault(name, ", ".join(_text(i) for i in item if i is not None))
        elif name:
            out.setdefault(name, item)
    return out


def _records(document: Any, path: str) -> list[dict[str, Any]]:
    for part in filter(None, path.split(".")):
        document = document.get(part) if isinstance(document, dict) else None
    if isinstance(document, dict):
        # {"items": [...], "total": 3}: the one list of objects there is
        lists = [v for v in document.values() if isinstance(v, list) and v and all(isinstance(i, dict) for i in v)]
        document = lists[0] if len(lists) == 1 else None
    if not isinstance(document, list) or not all(isinstance(i, dict) for i in document):
        raise AppError(422, "datasets.no_records")
    return document


def read_json(document: Any, path: str = "") -> Parsed:
    records = _records(document, path)
    if len(records) > Env.DATASETS_MAX_ROWS:
        raise AppError(422, "datasets.too_many_rows", max=Env.DATASETS_MAX_ROWS)
    rows = [_flat(r, {}) for r in records]
    names: dict[str, None] = {}
    for row in rows:
        names |= dict.fromkeys(row)
        if len(names) > MAX_COLUMNS:
            raise AppError(422, "datasets.too_many_columns", max=MAX_COLUMNS)
    return build(list(names), rows)


def read_file(name: str, data: bytes, path: str = "") -> Parsed:
    extension = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if extension == "xlsx":
        return _workbook(data)
    if extension == "csv":
        return _csv(data)
    if extension == "json":
        try:
            return read_json(json.loads(data.decode("utf-8-sig")), path)
        except (ValueError, RecursionError):
            raise AppError(422, "datasets.unreadable_file") from None
    raise AppError(422, "datasets.file_type")
