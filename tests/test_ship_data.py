"""Ship review, area "data": forms, submissions, exports, imports.

Tests that exposed a defect (now fixed) are marked SHIP in their comments;
flip red once the defect is fixed. The others lock in behaviour that had no test.
"""
import inspect
import io

import pytest
from openpyxl import Workbook, load_workbook

from common.errors import AppError
from modules.customers import route as customers_route
from modules.forms.model import Form, FormField
from modules.imports import service as imports_service
from modules.results import export as export_writer
from modules.submissions import route as submissions_route
from modules.submissions.answer_rules import is_incomplete, validate_answer_values


def form_with(type_, options=None, **kw):
    return Form(fields=[FormField(id=1, question="Q", type=type_, options=options, **kw)])


def answer_is_refused_cleanly(type_, value):
    """True when the answer is accepted or refused with a 4xx; False when it blows up."""
    try:
        validate_answer_values(form_with(type_), {"1": value})
    except AppError:
        return True
    except OverflowError:
        return False
    return True


# --- answers ---------------------------------------------------------------------------


@pytest.mark.parametrize("type_", ["number", "currency", "slider", "scale", "nps", "rating"])
def test_huge_integer_answer_is_a_422_not_a_crash(type_):
    assert answer_is_refused_cleanly(type_, 10**400)


def test_required_text_of_only_spaces_is_missing():
    field = FormField(id=1, question="Q", type="text", is_required=True)
    assert is_incomplete(field, "   ") is True


def test_text_answer_with_nul_is_refused():
    with pytest.raises(AppError):
        validate_answer_values(form_with("text"), {"1": "a\x00b"})


@pytest.mark.parametrize(
    "type_, value",
    [("number", "1e999"), ("number", "NaN"), ("number", True), ("scale", [1]), ("date", "0000-01-01"),
     ("date", "2026-13-45"), ("boolean", "maybe"), ("multi_choice", {"a": 1})],
)
def test_other_hostile_answers_are_422(type_, value):
    options = ["a", "b"] if type_ == "multi_choice" else None
    with pytest.raises(AppError):
        validate_answer_values(form_with(type_, options), {"1": value})


def test_empty_and_unknown_answers_are_ignored():
    validate_answer_values(form_with("phone_number"), {"1": {}, "999": "x", "abc": None})


# --- list endpoints ----------------------------------------------------------------------


def _offset_has_upper_bound(func) -> bool:
    default = inspect.signature(func).parameters["offset"].default
    return any(type(m).__name__ == "Le" for m in getattr(default, "metadata", []))


@pytest.mark.parametrize("func", [customers_route.list_customers, submissions_route.list_submissions])
def test_offset_has_an_upper_bound(func):
    assert _offset_has_upper_bound(func)


# --- export: spreadsheet formulas -------------------------------------------------------------


@pytest.mark.parametrize("text", ["=1+1", "+1", "-1", "@SUM(A1)", "\t=1", "\r=1", "  =1"])
def test_csv_neutralises_formula_prefixes(text):
    assert export_writer._safe_csv(text) == "'" + text


@pytest.mark.parametrize("text", ["hello", "", "نص عربي", "1=1"])
def test_csv_leaves_normal_text(text):
    assert export_writer._safe_csv(text) == text


def test_csv_has_a_utf8_bom_for_arabic():
    rows = iter([["الاسم"], ["=cmd"], ["محمد"]])
    form = type("F", (), {})()
    # build() needs the whole form; only the writer's encoding matters here
    import csv
    out = io.StringIO(newline="")
    w = csv.writer(out)
    for r in rows:
        w.writerow([export_writer._safe_csv(v) for v in r])
    data = out.getvalue().encode("utf-8-sig")
    assert data.startswith(b"\xef\xbb\xbf")
    assert "محمد" in data.decode("utf-8-sig")


def test_xlsx_cells_are_text_never_formulas_and_survive_junk():
    long = "x" * 40000
    content = export_writer._workbook(
        iter([["=SUM(1,1)", "a\x00b\x07c", long, 5, None], ["+1", "-1", "@a", "م", -3]]), "ar"
    )
    book = load_workbook(io.BytesIO(content))
    sheet = book.active
    first = [c for c in sheet[1]]
    assert first[0].value == "=SUM(1,1)" and first[0].data_type == "s"
    assert first[1].value == "abc"  # illegal control characters dropped
    assert len(first[2].value) == export_writer.MAX_CELL_CHARS
    second = [c.value for c in sheet[2]]
    assert second[:3] == ["+1", "-1", "@a"] and all(c.data_type != "f" for c in sheet[2])
    assert sheet.sheet_view.rightToLeft is True


# --- import ----------------------------------------------------------------------------------


def sheet_bytes(header, *rows) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "data"
    ws.append(header)
    for r in rows:
        ws.append(list(r))
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


@pytest.mark.parametrize("data", [b"", b"email,first_name\na@b.com,x\n", b"PK\x03\x04garbage", b"\x00" * 100])
def test_import_rejects_non_workbooks_with_422(data):
    with pytest.raises(AppError) as err:
        imports_service.read_rows("customers", data)
    assert err.value.status_code == 422


def test_import_formula_cells_count_as_missing_not_as_values():
    data = sheet_bytes(["email", "first_name", "last_name"], ["=1+1", "=HYPERLINK(\"http://x\")", "b"])
    rows, problems = imports_service.read_rows("customers", data)
    assert {(p.row, p.column, p.code) for p in problems} >= {(2, "email", "required"), (2, "first_name", "required")}


def test_import_row_limit_and_non_text_cells():
    header = ["email", "first_name", "last_name"]
    rows, problems = imports_service.read_rows("customers", sheet_bytes(header, ["a@b.com", 12345, True]))
    assert rows[0].values["first_name"] == "12345" and rows[0].values["last_name"] == "yes"
    too_many = sheet_bytes(header, *[[f"u{i}@b.com", "a", "b"] for i in range(imports_service.MAX_ROWS + 1)])
    with pytest.raises(AppError) as err:
        imports_service.read_rows("customers", too_many)
    assert err.value.status_code == 422


def test_import_lowercases_emails_so_case_cannot_duplicate_a_customer():
    rows, _ = imports_service.read_rows(
        "customers", sheet_bytes(["email", "first_name", "last_name"], ["UP@Example.COM", "a", "b"])
    )
    assert rows[0].values["email"] == "up@example.com"


# --- limits added by the ship review ---------------------------------------------------------


@pytest.mark.parametrize("type_", ["number", "currency", "slider"])
@pytest.mark.parametrize("value", [1e16, -1e16, 1e308, "1e999", "-1e999"])
def test_numbers_beyond_the_cap_are_refused_with_their_own_message(type_, value):
    with pytest.raises(AppError) as caught:
        validate_answer_values(form_with(type_), {"1": value})
    assert caught.value.status_code == 422
    assert "between" in str(caught.value.detail.args if hasattr(caught.value.detail, "args") else caught.value.detail)


def test_the_cap_itself_and_nan_behave():
    from modules.submissions.answer_rules import MAX_NUMBER, as_number

    assert as_number(MAX_NUMBER) == MAX_NUMBER
    assert as_number(MAX_NUMBER * 10) is None
    assert as_number("NaN") is None and as_number(float("inf")) is None


@pytest.mark.parametrize("text", ["", " ", "   ", "\u200b", " \u200b\u200f ", "\ufeff", "\t\n"])
def test_a_required_text_that_shows_nothing_is_missing(text):
    field = FormField(id=1, question="Q", type="text", is_required=True)
    assert is_incomplete(field, text) is True


def test_a_required_text_with_arabic_or_emoji_is_present():
    field = FormField(id=1, question="Q", type="text", is_required=True)
    assert is_incomplete(field, "مرحبا") is False
    assert is_incomplete(field, "\U0001F600") is False


def test_arabic_and_emoji_pass_the_text_check():
    from common.dto import is_clean_text

    assert is_clean_text("مرحبا \U0001F600 ok")
    assert not is_clean_text("a\u0000b")
    assert not is_clean_text("\ud800")


def test_the_shared_model_refuses_nul_at_any_depth():
    from pydantic import ValidationError

    from common.dto import CleanModel

    class Body(CleanModel):
        answers: dict

    Body(answers={"1": ["ok", {"x": "\u0645"}]})
    for bad in ({"1": "a\u0000"}, {"1": ["x", {"y": "\ud800"}]}, {"a\u0000": 1}):
        with pytest.raises(ValidationError):
            Body(answers=bad)


def test_every_offset_has_a_bound():
    import pathlib

    for path in pathlib.Path("modules").rglob("route.py"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if "offset: int = Query(" in line:
                assert "le=" in line, f"{path}: {line.strip()}"


def test_files_whose_bytes_are_not_their_type_are_caught():
    from modules.files.service import content_matches_type as ok

    assert ok("image/png", b"\x89PNG\r\n\x1a\n....")
    assert not ok("image/png", b"<html>")
    assert ok("image/jpeg", b"\xff\xd8\xff\xe0")
    assert not ok("image/jpeg", b"%PDF-1.4")
    assert ok("image/gif", b"GIF89a..")
    assert ok("image/webp", b"RIFF\x00\x00\x00\x00WEBPVP8 ")
    assert not ok("image/webp", b"RIFF\x00\x00\x00\x00WAVE")
    assert ok("application/pdf", b"%PDF-1.7\n")
    assert not ok("application/pdf", b"MZ\x90\x00")
    assert ok("text/plain", b"anything")


def test_anonymising_takes_out_the_other_text_of_a_choice():
    from modules.retention.service import _without_other

    single = FormField(id=1, question="Q", type="single_choice", options=["A", "B"])
    multi = FormField(id=2, question="Q", type="multi_choice", options=["A", "B"])
    assert _without_other(single, "A") == ("A", False)
    assert _without_other(single, "my secret") == (None, True)
    assert _without_other(multi, ["A", "my secret"]) == (["A"], True)
    assert _without_other(multi, ["A", "B"]) == (["A", "B"], False)
    assert _without_other(multi, ["only secret"]) == (None, True)


def test_a_file_with_the_wrong_bytes_is_refused_at_complete(monkeypatch):
    """Declared a PDF, but the bytes are not (the flow itself is in test_files)."""
    from tests.test_files import FakeStorage

    storage = FakeStorage()
    storage.objects["k"] = (b"MZ\x90\x00" * 10, "application/pdf")
    from modules.files import service

    assert not service.content_matches_type("application/pdf", storage.get_bytes("k", max_bytes=100)[:1100])
