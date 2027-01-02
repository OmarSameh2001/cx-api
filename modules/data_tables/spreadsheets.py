"""A data table's rows as an Excel file, and back (T4.3.4).

Reading, its limits and the report of problems are modules/imports': every
line is checked first, a file without problems is saved whole and only when
asked, and the same call without commit is the preview.

Without a key column every line is a new row. With one, a line changes the row
that holds the same value there, and a line no row matches becomes a new one.
"id" is the row's own id, which an exported file has in its first column: a
line without one is a new row, and one that is no row of the table is a
problem. An empty cell leaves a changed row's value as it is.

Dates and times are written as text, the way they are stored: Excel's own have
no time zone and lose part of a second. Text is never left as a formula.
"""

import io
import re
from functools import partial
from typing import Any, Iterable, Optional

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from sqlalchemy.orm import Session

from common import i18n
from common.errors import AppError
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.imports import service as imports
from modules.imports.dto import ImportResult

from . import repository, service, values
from .model import DataTable, DataTableRow

ID = "id"
EXPORT_MAX_ROWS = 20_000
EXPORT_BATCH = 500

_NO_ZONE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?")


# --- reading ---------------------------------------------------------------------


def _parse(key: str, type_: str, text: str) -> Any:
    """A cell's text as it is stored."""
    if type_ == "date":
        # a date cell arrives with a time
        text = text.removesuffix("T00:00:00")
    elif type_ == "datetime":
        text = text.replace(" ", "T", 1)
        if _NO_ZONE.fullmatch(text):
            text += "Z"
    try:
        return values.from_text(type_, text)
    except values.Invalid as exc:
        error = service._refused(exc.kind, key)
        raise imports.BadCell(error.code, **error.params) from None


def _wanted(table: DataTable, key: Optional[str]) -> list[imports.Column]:
    """With a key column a file may hold only some of the columns, so the
    required ones are checked row by row."""
    found = [
        # an exported file has it. It says nothing unless rows are matched by it
        imports.Column(ID, parse=partial(_parse, ID, "link") if key == ID else None),
    ]
    for c in table.definition["columns"]:
        required = c["key"] == key or (key is None and c["required"])
        if c["type"] == "boolean":
            found.append(imports.Column(c["key"], required, kind="bool"))
        else:
            found.append(imports.Column(c["key"], required, parse=partial(_parse, c["key"], c["type"])))
    return found


def _as_read(value: Any) -> Any:
    """A stored value as it comes back from a file: cells are read without outer spaces."""
    return value.strip() if isinstance(value, str) else value


def _match(
    db: Session, table: DataTable, rows: list[imports.Row], key: str, plan: imports.Plan, *, lock: bool
) -> dict[int, DataTableRow]:
    """The row each line changes, by the line's number."""
    imports._duplicates(rows, key, plan)
    text = any(c["key"] == key and c["type"] == "text" for c in table.definition["columns"])
    asked = {r.values[key] for r in rows if key in r.values}
    there: dict[Any, list[DataTableRow]] = {}
    for row in repository.rows_with(db, table.id, table.organisation_id, key, sorted(asked), lock=lock, trimmed=text):
        there.setdefault(row.id if key == ID else _as_read(row.data[key]), []).append(row)
    matched = {}
    for line in rows:
        if key not in line.values:
            continue
        found = there.get(line.values[key], [])
        if len(found) > 1:
            plan.problems.append(imports.Problem(line.number, key, "data_tables.key_ambiguous", {"column": key}))
        elif found:
            matched[line.number] = found[0]
        elif key == ID:
            plan.problems.append(imports.Problem(line.number, key, "data_tables.row_not_found"))
    return matched


def import_rows(
    db: Session, table_id: int, employee: EmployeePrincipal, *, data: bytes, commit: bool, key_column: Optional[str]
) -> tuple[ImportResult, list[imports.Problem]]:
    # matched by a column, a line that finds no row adds one: alone, so two
    # files at the same time don't both add it
    table = service._writable(db, table_id, employee, shared=not (commit and key_column))
    columns = {c["key"]: c for c in table.definition["columns"]}
    if key_column is not None and key_column != ID:
        if key_column not in columns or columns[key_column]["type"] == "boolean":
            raise AppError(422, "data_tables.bad_key_column", column=key_column)
    # the keys as they are: two of them may differ only in their case
    rows, problems = imports.read_columns(_wanted(table, key_column), data, header_key=imports._cell)
    result = ImportResult(kind="data_table", rows=len(rows))
    if problems and not rows:
        return result, problems

    bad = {p.row for p in problems}
    rows = [r for r in rows if r.number not in bad]
    plan = imports.Plan()
    matched = _match(db, table, rows, key_column, plan, lock=commit) if key_column else {}
    changes: list[tuple[dict, dict]] = []
    for line in rows:
        sent = {k: v for k, v in line.values.items() if k != ID}
        before = matched[line.number].data if line.number in matched else {}
        # the spaces that reading the file took off aren't a change
        after = {**before, **{k: v for k, v in sent.items() if k not in before or _as_read(before[k]) != v}}
        changes.append((before, after))
        for key, column in columns.items():
            if column["required"] and key not in after:
                plan.problems.append(imports.Problem(line.number, key, "required", {"column": key}))
        if line.number not in matched:
            plan.created += 1
        elif after != before:
            plan.updated += 1
        else:
            plan.unchanged += 1
    for place, key in service._bad_links(db, table, employee, changes, hold=commit):
        plan.problems.append(
            imports.Problem(rows[place].number, key, "data_tables.link_not_found", {"column": key})
        )
    problems = sorted(problems + plan.problems, key=lambda p: (p.row or 0, p.column or ""))
    result = result.model_copy(
        update={"created": plan.created, "updated": plan.updated, "unchanged": plan.unchanged}
    )
    if problems or not commit:
        return result, problems

    new = []
    rewritten: dict[str, list[int]] = {}  # by column
    for line, (before, after) in zip(rows, changes):
        row = matched.get(line.number)
        if row is None:
            new.append(DataTableRow(
                organisation_id=table.organisation_id, table_id=table.id, data=after,
                created_by=employee.id, updated_by=employee.id,
            ))
        elif after != before:
            for key in columns:
                if after.get(key) != before.get(key):
                    rewritten.setdefault(key, []).append(row.id)
            row.data = after
            row.updated_by = employee.id
    for key, row_ids in rewritten.items():
        repository.forget_sources(db, table.organisation_id, row_ids, [key])
    repository.add_rows(db, new)
    audit.record(db, "data_table.imported", entity=table, data={
        "title": table.name, "rows": result.rows, "created": plan.created, "updated": plan.updated,
        "key_column": key_column,
    })
    db.commit()
    return result.model_copy(update={"committed": True}), []


# --- writing ---------------------------------------------------------------------


def _line(sheet, line: Iterable[Any], *, bold: bool = False) -> None:
    cells = []
    for value in line:
        if isinstance(value, str):
            value = ILLEGAL_CHARACTERS_RE.sub("", value)
        cell = WriteOnlyCell(sheet, value=value)
        if isinstance(value, str):
            # text, whatever it starts with. The prefix keeps it so when
            # somebody edits the cell
            cell.data_type = "s"
            if value.lstrip()[:1] in ("=", "+", "-", "@"):
                cell.quotePrefix = True
        if bold:
            cell.font = Font(bold=True)
        cells.append(cell)
    sheet.append(cells)


def _sheet(book: Workbook, title: str, locale: str, widths: list[int]):
    sheet = book.create_sheet(title)
    sheet.sheet_view.rightToLeft = locale == "ar"
    sheet.freeze_panes = "A2"
    for i, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(i)].width = width
    return sheet


def _saved(book: Workbook) -> bytes:
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def template(db: Session, table_id: int, employee: EmployeePrincipal, locale: str) -> bytes:
    """An empty sheet with the table's columns, and one that says what each takes."""
    table = service._get(db, table_id, employee)
    columns = table.definition["columns"]
    book = Workbook(write_only=True)
    _line(_sheet(book, "data", locale, [max(16, len(c["key"]) + 4) for c in columns]), [c["key"] for c in columns],
          bold=True)
    help_sheet = _sheet(book, "help", locale, [24, 12, 90])
    _line(help_sheet, [i18n.t(f"imports.help_{name}", locale) for name in ("column", "required", "description")],
          bold=True)
    yes, no = i18n.t("imports.yes", locale), i18n.t("imports.no", locale)
    for c in columns:
        takes = i18n.t(f"data_tables.help_{c['type']}", locale)
        _line(help_sheet, [c["key"], yes if c["required"] else no, f"{c['label']}: {takes}" if c["label"] else takes])
    _line(help_sheet, [ID, no, i18n.t("data_tables.help_id", locale)])
    return _saved(book)


def export(db: Session, table_id: int, employee: EmployeePrincipal, locale: str) -> bytes:
    """Every row, its id first. A link is the id of its row, as in an import,
    so nothing is said of another table. The rows are read first, and the
    connection goes back while the workbook is built, which takes far longer."""
    table = service._get(db, table_id, employee)
    total = repository.count_rows(db, table.id, table.organisation_id)
    if total > EXPORT_MAX_ROWS:
        raise AppError(422, "data_tables.export_too_many", max=EXPORT_MAX_ROWS, total=total)
    keys = [c["key"] for c in table.definition["columns"]]
    lines: list[list[Any]] = []
    while batch := repository.rows_after(
        db, table.id, table.organisation_id, after=lines[-1][0] if lines else 0, limit=EXPORT_BATCH
    ):
        lines += ([row_id, *(data.get(k) for k in keys)] for row_id, data in batch)
    db.rollback()

    book = Workbook(write_only=True)
    sheet = _sheet(book, "data", locale, [10, *(max(16, len(k) + 4) for k in keys)])
    _line(sheet, [ID, *keys], bold=True)
    for line in lines:
        _line(sheet, line)
    content = _saved(book)
    # the rows leave the app: who took them is kept. Read again, as the table,
    # or the caller's way to it, may be gone by now
    table = service._get(db, table_id, employee)
    audit.record(db, "data_table.exported", entity=table, data={"title": table.name, "rows": len(lines)})
    db.commit()
    return content
