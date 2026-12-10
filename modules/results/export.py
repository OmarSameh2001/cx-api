"""A form's responses as a CSV or Excel file (T2.7.5): one row per response,
one column per question (one per row of a grid).

Questions are followed by key, so a response to any version lands in the
question's one column; questions since removed come last. What people typed
is never left as a formula: Excel cells are written as text, and CSV cells
that a spreadsheet would run start with an apostrophe.
"""
import csv
import io
from datetime import datetime, timezone
from typing import Any, Iterable, Optional, Sequence

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font

from common import i18n
from modules.forms import behaviour
from modules.forms.dto import DISPLAY_TYPES, GRID_TYPES, read_config, split_choices
from modules.forms.model import VersionField
from modules.submissions.answer_rules import NOT_APPLICABLE, as_number

CSV_TYPE = "text/csv; charset=utf-8"
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
NUMBER_TYPES = {"scale", "nps", "rating", "number", "currency", "slider"}
MAX_CELL_CHARS = 32767  # Excel's own limit


class _Question:
    """A question's column, or one per row for a grid."""

    def __init__(self, key: str, field: VersionField):
        self.key = key
        self.field = field
        self.rows: list[str] = []
        if field.type in GRID_TYPES:
            config = read_config(field.type, field.config)
            self.rows = list(config.rows) if config else []

    def add_rows(self, field: VersionField) -> None:
        """Rows an older version had stay exportable."""
        if field.type in GRID_TYPES:
            config = read_config(field.type, field.config)
            self.rows += [r for r in (config.rows if config else []) if r not in self.rows]

    def headers(self) -> list[str]:
        title = self.field.question or self.key
        return [f"{title} [{row}]" for row in self.rows] if self.field.type in GRID_TYPES else [title]

    def cells(self, field: Optional[VersionField], answer: Any, locale: str, labeller=None) -> list[Any]:
        if self.field.type in GRID_TYPES:
            answer = answer if isinstance(answer, dict) else {}
            return [_joined(answer.get(row)) for row in self.rows]
        shown = field or self.field
        if shown.type == "lookup" and labeller is not None:
            # the picked item's name, not its code (T2.10.10)
            return [labeller(shown, answer)]
        return [_answer(shown.type, answer, locale, shown.options)]


def _joined(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return "; ".join(str(v) for v in value)
    return value if value is None else str(value)


def _answer(field_type: str, value: Any, locale: str, options: Optional[Sequence[str]] = None) -> Any:
    if value is None or value == "" or value == []:
        return None
    if field_type == "boolean":
        truth = str(value).strip().lower()
        if truth in ("true", "false"):
            return i18n.t("results.value_yes" if truth == "true" else "results.value_no", locale)
    if field_type == "scale" and value == NOT_APPLICABLE:
        return i18n.t("results.value_na", locale)
    if field_type in NUMBER_TYPES:
        number = as_number(value)
        if number is not None:
            return int(number) if number == int(number) else number
    if field_type == "file" and isinstance(value, (dict, list)):
        # one file, or several (T2.10.6)
        items = value if isinstance(value, list) else [value]
        return _joined([str(v.get("name") or "") for v in items if isinstance(v, dict)])
    if field_type == "ranking" and isinstance(value, list):
        # first to last (T2.10.9)
        return " > ".join(str(v) for v in value)
    if field_type == "multi_choice" and isinstance(value, str):
        return _joined(split_choices(value, list(options or [])))
    return _joined(value)


def _utc(value: Optional[datetime]) -> Optional[datetime]:
    """Without its zone (the header says UTC): Excel has no time zones."""
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.replace(microsecond=0)


def _questions(form, versions: Sequence[Any]) -> tuple[list[_Question], dict[tuple[Optional[int], str], VersionField]]:
    """The questions, current version's first in order, then older ones; and
    each version's fields by (version id, answer id)."""
    ordered = sorted(versions, key=lambda v: (v.id != form.current_version_id, -v.number))
    questions: dict[str, _Question] = {}
    fields: dict[tuple[Optional[int], str], VersionField] = {}
    for version in ordered:
        rows = [VersionField.from_snapshot(f) for f in (version.snapshot or {}).get("fields") or []]
        sections = {s["id"]: s.get("order", 0) for s in (version.snapshot or {}).get("sections") or []}
        for field in sorted(rows, key=lambda f: (sections.get(f.section_id, 0), f.order, f.id)):
            if field.type in DISPLAY_TYPES:
                continue
            fields[(version.id, str(field.id))] = field
            key = field.key or str(field.id)
            if key in questions:
                questions[key].add_rows(field)
            else:
                questions[key] = _Question(key, field)
    return list(questions.values()), fields


def _rows(form, versions, submissions: Iterable[Any], *, locale: str, question_keys, labeller=None) -> Iterable[list[Any]]:
    """The header, then one list of cells per response."""
    from modules.results import service as results_service
    from modules.submissions import service as submissions_service

    def t(name: str) -> str:
        return i18n.t(f"results.{name}", locale)

    questions, fields = _questions(form, versions)
    if question_keys is not None:
        wanted = set(question_keys)
        questions = [q for q in questions if q.key in wanted]
    hidden = behaviour.settings_of(form).hidden_fields
    yield [
        t("col_id"), t("col_status"), t("col_started"), t("col_submitted"), t("col_seconds"),
        t("col_respondent"), t("col_email"), t("col_phone"), t("col_subject_employee"), t("col_subject_unit"),
        t("col_score"), t("col_band"), t("col_passed"),
        *(h.label or h.key for h in hidden),
        *(title for q in questions for title in q.headers()),
    ]
    by_version: dict[int, dict[str, tuple[VersionField, str]]] = {}
    for (version_id, answer_id), field in fields.items():
        by_version.setdefault(version_id, {})[field.key or answer_id] = (field, answer_id)
    current = by_version.get(form.current_version_id, {})

    for s in submissions:
        anonymous = submissions_service.is_anonymous_row(s)
        contact = s.contact or {}
        person = s.employee or s.customer
        scores = s.scores or {}
        final = submissions_service._score_is_final(s) or bool(scores.get("overridden"))
        passed = scores.get("passed") if final else None
        mine = by_version.get(s.form_version_id, current)
        answers = s.answers or {}
        cells: list[Any] = [
            s.id, t(f"status_{s.status}"), _utc(s.started_at), _utc(s.submitted_at),
            results_service.duration_of(s),
            t("value_anonymous") if anonymous else _person(s),
            None if anonymous else contact.get("email") or getattr(person, "email", None),
            None if anonymous else contact.get("phone") or getattr(person, "phone", None),
            _full_name(s.subject_employee), s.subject_unit.name if s.subject_unit else None,
            s.score if final else None,
            scores.get("band") if final else None,
            None if passed is None else t("value_yes" if passed else "value_no"),
            *((s.hidden_fields or {}).get(h.key) for h in hidden),
        ]
        for q in questions:
            field, answer_id = mine.get(q.key, (None, None))
            cells += q.cells(field, answers.get(answer_id) if answer_id else None, locale, labeller)
        yield cells


def _full_name(person) -> Optional[str]:
    return f"{person.first_name} {person.last_name}".strip() if person is not None else None


def _person(s) -> Optional[str]:
    if s.employee is not None:
        return _full_name(s.employee)
    contact = s.contact or {}
    return f"{contact.get('first_name') or ''} {contact.get('last_name') or ''}".strip() or _full_name(s.customer)


def _safe_csv(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, str) and value.lstrip(" ")[:1] in ("=", "+", "-", "@", "\t", "\r", "\n"):
        # a spreadsheet would run it as a formula
        return "'" + value
    return value


def build(
    form, versions: Sequence[Any], submissions: Iterable[Any], *, locale: str, format: str,
    question_keys: Optional[Sequence[str]] = None, labeller=None,
) -> tuple[bytes, str]:
    rows = _rows(form, versions, submissions, locale=locale, question_keys=question_keys, labeller=labeller)
    if format == "csv":
        out = io.StringIO(newline="")
        writer = csv.writer(out)
        for row in rows:
            writer.writerow([_safe_csv(v) for v in row])
        # the BOM tells Excel the file is UTF-8 (Arabic)
        return out.getvalue().encode("utf-8-sig"), CSV_TYPE
    return _workbook(rows, locale), XLSX_TYPE


def _workbook(rows: Iterable[list[Any]], locale: str) -> bytes:
    book = Workbook(write_only=True)
    sheet = book.create_sheet(i18n.t("results.sheet_name", locale))
    sheet.sheet_view.rightToLeft = locale == "ar"
    sheet.freeze_panes = "A2"
    bold = Font(bold=True)
    for number, row in enumerate(rows):
        cells = []
        for value in row:
            if isinstance(value, str):
                value = ILLEGAL_CHARACTERS_RE.sub("", value)[:MAX_CELL_CHARS]
            cell = WriteOnlyCell(sheet, value=value)
            if isinstance(value, str):
                cell.data_type = "s"  # never a formula, whatever it starts with
            if number == 0:
                cell.font = bold
            cells.append(cell)
        sheet.append(cells)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()
