"""E2.10, T2.10.1-T2.10.8: the Google Forms question options. Answer checks,
what rules read, per-question shuffling, grading and results for each."""

import json
from datetime import date

import pytest
from pydantic import ValidationError

from common.errors import AppError
from modules.forms import behaviour, logic
from modules.forms.dto import (
    FormFieldCreate,
    respondent_config,
    validate_question_config,
    validate_question_scoring,
)
from modules.forms.model import Form, FormField
from modules.results import export as results_export
from modules.results.service import _typed, summarize_question
from modules.submissions import service as subs_service
from modules.submissions.answer_rules import validate_answer_values
from tests.conftest import make_form, republish


def form_with(type_, options=None, config=None, **attrs):
    return Form(fields=[FormField(id=1, question="Q", type=type_, options=options, config=config, **attrs)])


def check(type_, value, options=None, config=None, *, draft=False):
    validate_answer_values(form_with(type_, options, config), {"1": value}, draft=draft)


def refused(type_, value, options=None, config=None, *, draft=False) -> AppError:
    with pytest.raises(AppError) as e:
        check(type_, value, options, config, draft=draft)
    assert e.value.status_code == 422
    return e.value


def create(**data):
    return FormFieldCreate.model_validate({"question": "Q", **data})


# ── T2.10.1 response validation ───────────────────────────────────────────────

@pytest.mark.parametrize("rule, ok, bad", [
    ({"kind": "number", "op": "gt", "value": 5}, "6", "5"),
    ({"kind": "number", "op": "gte", "value": 5}, "5", "4.9"),
    ({"kind": "number", "op": "lt", "value": 5}, "4", "5"),
    ({"kind": "number", "op": "lte", "value": 5}, "5", "6"),
    ({"kind": "number", "op": "eq", "value": 7}, "7", "8"),
    ({"kind": "number", "op": "ne", "value": 7}, "8", "7"),
    ({"kind": "number", "op": "between", "value": 1, "value2": 3}, "2", "4"),
    ({"kind": "number", "op": "not_between", "value": 1, "value2": 3}, "4", "2"),
    ({"kind": "number", "op": "is_number"}, "-3.5", "three"),
    ({"kind": "number", "op": "whole"}, "12", "12.5"),
    ({"kind": "text", "op": "contains", "value": "ACME"}, "I work at acme ltd", "elsewhere"),
    ({"kind": "text", "op": "not_contains", "value": "bad"}, "all good", "so BAD"),
    ({"kind": "text", "op": "email"}, "ann@acme.io", "ann@"),
    ({"kind": "text", "op": "url"}, "https://acme.io/x?y=1", "not a site"),
    ({"kind": "text", "op": "url"}, "www.acme.com", "http://"),
    ({"kind": "length", "op": "min", "value": 3}, "abc", "ab"),
    ({"kind": "length", "op": "max", "value": 3}, "abc", "abcd"),
    ({"kind": "regex", "op": "matches", "value": "[A-Z]{3}-[0-9]{2}"}, "ABC-12", "ABC-123"),
    ({"kind": "regex", "op": "not_matches", "value": "[0-9]+"}, "12a", "123"),
    ({"kind": "regex", "op": "contains", "value": "[0-9]"}, "a1", "ab"),
    ({"kind": "regex", "op": "not_contains", "value": "[0-9]"}, "ab", "a1"),
])
def test_short_answer_validation(rule, ok, bad):
    config = validate_question_config("text", {"validation": rule})
    check("text", ok, config=config)
    refused("text", bad, config=config)
    # a draft is saved mid-typing: the rule waits for the submit
    check("text", bad, config=config, draft=True)


def test_numbers_in_arabic_digits_count():
    config = {"validation": {"kind": "number", "op": "between", "value": 10, "value2": 20}}
    check("text", "١٥", config=config)
    check("text", "١٢٫٥", config=config)
    refused("text", "٢٥", config=config)


def test_a_custom_message_replaces_the_standard_one():
    config = {"validation": {"kind": "length", "op": "min", "value": 5, "message": "Write at least a sentence"}}
    error = refused("text", "hi", config=config)
    assert error.code == "submissions.answer_custom"
    assert "Write at least a sentence" in error.detail
    plain = refused("text", "hi", config={"validation": {"kind": "length", "op": "min", "value": 5}})
    assert plain.code == "submissions.answer_invalid"


def test_long_answers_take_length_and_patterns_only():
    validate_question_config("long_text", {"validation": {"kind": "length", "op": "min", "value": 20}})
    with pytest.raises(ValueError):
        validate_question_config("long_text", {"validation": {"kind": "number", "op": "gt", "value": 1}})
    refused("long_text", "short", config={"validation": {"kind": "length", "op": "min", "value": 20}})


@pytest.mark.parametrize("rule", [
    {"kind": "regex", "op": "matches", "value": "(a)\\1"},  # RE2 has no backreferences
    {"kind": "regex", "op": "matches", "value": "["},
    {"kind": "regex", "op": "matches", "value": "a" * 201},
    {"kind": "number", "op": "between", "value": 1},
    {"kind": "number", "op": "between", "value": 5, "value2": 1},
    {"kind": "number", "op": "gt"},
    {"kind": "text", "op": "contains"},
    {"kind": "length", "op": "min", "value": 0},
    {"kind": "other", "op": "x"},
])
def test_bad_rules_are_refused_on_save(rule):
    with pytest.raises(ValueError):
        validate_question_config("text", {"validation": rule})


def test_a_pattern_that_would_take_exponential_time_elsewhere_is_quick():
    config = {"validation": {"kind": "regex", "op": "matches", "value": "(a+)+$"}}
    refused("text", "a" * 4000 + "!", config=config)


# ── T2.10.2 "Other" ───────────────────────────────────────────────────────────

def test_other_text_is_an_answer_only_when_allowed():
    on = {"allow_other": True}
    check("single_choice", "My own words", ["A", "B"], on)
    check("single_choice", "A", ["A", "B"], on)
    refused("single_choice", "My own words", ["A", "B"])
    refused("single_choice", "   ", ["A", "B"], on)
    refused("single_choice", "x" * 501, ["A", "B"], on)
    check("multi_choice", ["A", "mine"], ["A", "B"], on)
    refused("multi_choice", ["mine", "also mine"], ["A", "B"], on)
    refused("multi_choice", ["A", "mine"], ["A", "B"])


def test_other_is_not_offered_on_dropdowns():
    with pytest.raises(ValueError):
        validate_question_config("dropdown", {"allow_other": True})
    with pytest.raises(ValueError):
        validate_question_config("image_choice", {"allow_other": True})


def test_rules_read_the_other_text_as_other():
    field = FormField(id=1, type="single_choice", options=["A", "B"], config={"allow_other": True})
    assert logic.answer_value(field, "My own") == logic.OTHER
    assert logic.answer_value(field, "B") == "B"


def test_other_answers_are_one_value_in_the_summary():
    field = FormField(id=1, key="k1", question="Q", type="single_choice", options=["A", "B"],
                      config={"allow_other": True})
    summary = summarize_question(field, {"submissions": 6}, {"A": 2, "mine": 1, "ours": 3}, {})
    assert {v.value: v.count for v in summary.distribution} == {"A": 2, "B": 0, "__other__": 4}
    assert summary.samples == ["ours", "mine"]


def test_an_option_renamed_since_isnt_taken_for_other():
    """Version 1 offered "Old A"; answers to it stay apart from "Other"."""
    field = FormField(id=1, key="k1", question="Q", type="single_choice", options=["A", "B"],
                      config={"allow_other": True})
    summary = summarize_question(field, {"submissions": 6}, {"A": 2, "Old A": 3, "mine": 1}, {},
                                 frozenset({"Old A", "A", "B"}))
    assert {v.value: v.count for v in summary.distribution} == {"A": 2, "B": 0, "__other__": 1, "Old A": 3}
    assert summary.samples == ["mine"]


def test_other_never_matches_the_key():
    form = make_form(published=False, type="exam", sections=None)
    form.fields = [FormField(id=1, key="k1", question="Q", type="single_choice", options=["A", "B"],
                             config={"allow_other": True}, right_answer="A", score_weight=1, order=0)]
    republish(form)
    assert subs_service.grade(form, {"1": "A"}).total == 100
    assert subs_service.grade(form, {"1": "A really"}).total == 0


# ── T2.10.3 how many checkboxes ───────────────────────────────────────────────

def test_selection_limits():
    opts = ["A", "B", "C", "D"]
    check("multi_choice", ["A", "B"], opts, {"min_selected": 2})
    refused("multi_choice", ["A"], opts, {"min_selected": 2})
    refused("multi_choice", ["A", "B", "C"], opts, {"max_selected": 2})
    exact = {"min_selected": 2, "max_selected": 2}
    check("multi_choice", ["A", "D"], opts, exact)
    assert refused("multi_choice", ["A"], opts, exact).params["problem"].code == "submissions.problem_select_exact"
    # an "Other" text counts as one of the picks
    check("multi_choice", ["A", "mine"], opts, {"allow_other": True, "min_selected": 2})
    # a draft can be half picked
    check("multi_choice", ["A"], opts, {"min_selected": 2}, draft=True)
    check("image_choice", ["A", "B"], opts, {"multiple": True, "max_selected": 2})
    refused("image_choice", ["A", "B", "C"], opts, {"multiple": True, "max_selected": 2})


def test_selection_limits_must_fit_the_options():
    with pytest.raises(ValidationError):
        create(type="multi_choice", options=["A", "B"], config={"min_selected": 3})
    with pytest.raises(ValueError):
        validate_question_config("multi_choice", {"min_selected": 3, "max_selected": 2})
    # "Other" makes one more possible pick
    create(type="multi_choice", options=["A", "B"], config={"min_selected": 3, "allow_other": True})


# ── T2.10.4 shuffling per question ────────────────────────────────────────────

def shuffle_form(*fields):
    form = make_form(published=False)
    form.fields = list(fields)
    republish(form)
    return form


def test_one_question_can_shuffle_its_options_and_a_grid_its_rows():
    options = [f"O{i}" for i in range(12)]
    rows = [f"R{i}" for i in range(12)]
    form = shuffle_form(
        FormField(id=1, key="k1", question="Mixed", type="single_choice", options=options,
                  config={"shuffle_options": True}, order=0),
        FormField(id=2, key="k2", question="Kept", type="single_choice", options=options, order=1),
        FormField(id=3, key="k3", question="Grid", type="choice_grid", order=2,
                  config={"rows": rows, "columns": ["Yes", "No"], "shuffle_rows": True}),
    )
    order = behaviour.shuffled_order(form, seed=7)
    assert set(order["options"]) == {"1"}
    assert sorted(order["options"]["1"]) == sorted(options) and order["options"]["1"] != options
    assert sorted(order["rows"]["3"]) == sorted(rows) and order["rows"]["3"] != rows
    # the same seed gives the same order
    assert behaviour.shuffled_order(form, seed=7) == order

    class Shown:
        def __init__(self, f):
            self.id, self.order, self.options, self.config = f.id, f.order, list(f.options or []), dict(f.config or {})

    shown = [Shown(f) for f in form.fields]
    behaviour.apply_order(shown, order)
    assert shown[0].options == order["options"]["1"]
    assert shown[1].options == options
    # the rows are shown shuffled, but rules still read them in the form's
    # order (q.k3.0 is R0 in the browser as on the server)
    assert shown[2].config["row_order"] == order["rows"]["3"]
    assert shown[2].config["rows"] == rows


def test_nothing_shuffles_without_a_setting():
    form = shuffle_form(FormField(id=1, key="k1", question="Q", type="single_choice", options=["A", "B"], order=0))
    assert behaviour.shuffled_order(form, seed=1) is None


# ── T2.10.5 grids and quiz keys ───────────────────────────────────────────────

GRID = {"rows": ["Mon", "Tue", "Wed"], "columns": ["Early", "Late", "Off"]}


def test_one_response_per_column():
    config = {**GRID, "one_per_column": True}
    check("choice_grid", {"Mon": "Early", "Tue": "Late"}, config=config)
    refused("choice_grid", {"Mon": "Early", "Tue": "Early"}, config=config)
    refused("checkbox_grid", {"Mon": ["Early", "Late"], "Tue": ["Late"]}, config=config)
    with pytest.raises(ValueError):
        validate_question_config("choice_grid", {"rows": ["A", "B", "C"], "columns": ["X", "Y"], "one_per_column": True})


def test_a_grid_key_is_checked_and_stored_in_row_order():
    field = create(type="choice_grid", config=GRID, right_answer=json.dumps({"Tue": "Late", "Mon": "Early"}))
    assert json.loads(field.right_answer) == {"Mon": "Early", "Tue": "Late"}
    assert list(json.loads(field.right_answer)) == ["Mon", "Tue"]
    with pytest.raises(ValidationError):
        create(type="choice_grid", config=GRID, right_answer=json.dumps({"Sun": "Early"}))
    with pytest.raises(ValidationError):
        create(type="choice_grid", config=GRID, right_answer=json.dumps({"Mon": ["Early"]}))
    with pytest.raises(ValidationError):
        create(type="choice_grid", config=GRID, right_answer="Early")
    boxes = create(type="checkbox_grid", config=GRID, right_answer=json.dumps({"Mon": ["Early", "Late"]}))
    assert json.loads(boxes.right_answer) == {"Mon": ["Early", "Late"]}
    # Likert is scored by points, never by a key
    assert create(type="likert", config={"rows": ["Clean"]}, right_answer=json.dumps({"Clean": "Agree"})).right_answer is None


def grid_exam(type_, key):
    form = make_form(published=False, type="exam", sections=None)
    form.fields = [FormField(id=1, key="k1", question="Shifts", type=type_, config=GRID,
                             right_answer=json.dumps(key), score_weight=1, order=0)]
    republish(form)
    return form


def test_grid_rows_each_earn_their_share():
    form = grid_exam("choice_grid", {"Mon": "Early", "Tue": "Late"})
    assert subs_service.grade(form, {"1": {"Mon": "Early", "Tue": "Late", "Wed": "Off"}}).total == 100
    assert subs_service.grade(form, {"1": {"Mon": "Early", "Tue": "Off"}}).total == 50
    boxes = grid_exam("checkbox_grid", {"Mon": ["Early", "Late"]})
    assert subs_service.grade(boxes, {"1": {"Mon": ["Late", "Early"]}}).total == 100
    assert subs_service.grade(boxes, {"1": {"Mon": ["Early"]}}).total == 0


def test_a_grid_without_a_key_isnt_graded():
    form = grid_exam("choice_grid", {})
    form.fields[0].right_answer = None
    assert subs_service.grade_kind(form.fields[0]) is None


def test_accepted_short_answers_match_as_written():
    assert validate_question_scoring("text", None, {"accepted": [" Riyadh ", "الرياض", "Riyadh"]}) == {
        "accepted": ["Riyadh", "الرياض"],
    }
    with pytest.raises(ValueError):
        validate_question_scoring("long_text", None, {"accepted": ["x"]})
    form = make_form(published=False, type="exam", sections=None)
    form.fields = [FormField(id=1, key="k1", question="Capital?", type="text", score_weight=1, order=0,
                             scoring={"accepted": ["Riyadh", "الرياض"]})]
    republish(form)
    assert subs_service.grade_kind(form.fields[0]) == "key"
    for answer in ("riyadh", "  RIYADH ", "الرياض", "الریاض", "الرِّياض"):
        assert subs_service.grade(form, {"1": answer}).total == 100, answer
    assert subs_service.grade(form, {"1": "Jeddah"}).total == 0
    assert subs_service.grade(form, {"1": "Riyadh city"}).total == 0


# ── T2.10.6 several files ─────────────────────────────────────────────────────

def test_several_files_up_to_the_limit():
    files = [{"file_id": i} for i in range(1, 6)]
    check("file", files, config={"max_files": 5})
    check("file", {"file_id": 1}, config={"max_files": 5})
    refused("file", files + [{"file_id": 6}], config={"max_files": 5})
    refused("file", [{"file_id": 1}, {"file_id": 1}], config={"max_files": 5})
    refused("file", [{"file_id": 1}], config=None)
    refused("file", [{"file_id": "x"}], config={"max_files": 5})
    with pytest.raises(ValueError):
        validate_question_config("file", {"max_files": 3})


def test_several_files_read_and_export():
    field = FormField(id=1, type="file")
    assert logic.answer_value(field, [{"file_id": 3}, {"file_id": 4}]) is True
    assert results_export._answer("file", [{"name": "a.pdf"}, {"name": "b.png"}], "en") == "a.pdf; b.png"
    assert results_export._answer("file", {"name": "a.pdf"}, "en") == "a.pdf"


# ── T2.10.7 dates and durations ───────────────────────────────────────────────

@pytest.mark.parametrize("config, ok, bad", [
    (None, "2026-12-03", "2026-02-30"),
    ({"include_time": True}, "2026-12-03T09:30", "2026-12-03"),
    ({"include_year": False}, "--02-29", "--02-30"),
    ({"include_year": False}, "--12-03", "2026-12-03"),
    ({"include_year": False, "include_time": True}, "--12-03T23:59", "--12-03T24:00"),
])
def test_date_answers_take_the_asked_form(config, ok, bad):
    check("date", ok, config=config)
    refused("date", bad, config=config)


def test_durations():
    config = {"mode": "duration"}
    check("time", "01:30:00", config=config)
    check("time", "100:00:59", config=config)
    refused("time", "01:30", config=config)
    refused("time", "01:60:00", config=config)
    refused("time", "01:30:00")  # a time of day by default


def test_stored_values_for_new_date_and_time_forms():
    assert _typed("date", "2026-12-03") == {"value_date": date(2026, 12, 3)}
    assert _typed("date", "--12-03") == {"value_text": "--12-03"}
    assert _typed("date", "2026-12-03T09:30") == {"value_text": "2026-12-03T09:30"}
    assert _typed("time", "01:30:15") == {"value_text": "01:30:15", "value_number": 5415.0}
    assert _typed("time", "09:30") == {"value_text": "09:30"}


# ── T2.10.8 scales and ratings ────────────────────────────────────────────────

def test_two_point_scales_and_rating_icons():
    assert validate_question_config("scale", {"min": 1, "max": 2}) == {"max": 2}
    check("scale", 2, config={"max": 2})
    refused("scale", 3, config={"max": 2})
    assert validate_question_config("rating", {"icon": "heart"}) == {"icon": "heart"}
    assert respondent_config("rating", {"icon": "thumb"}) == {"levels": 5, "icon": "thumb"}
    with pytest.raises(ValueError):
        validate_question_config("rating", {"icon": "smiley"})
