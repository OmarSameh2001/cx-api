"""E2.10, T2.10.9: the ranking question. Its config and answer key, the
answer checks, what rules read, grading against a key order, and the
results summary (average place, share ranked first)."""

import json

import pytest
from pydantic import ValidationError

from common.errors import AppError
from modules.forms import logic
from modules.forms.dto import FormFieldCreate, validate_question_config
from modules.forms.model import Form, FormField
from modules.results import export as results_export
from modules.results.service import ranking_summary, _typed
from modules.submissions import service as subs_service
from modules.submissions.answer_rules import validate_answer_values
from tests.conftest import make_form, republish

OPTIONS = ["Price", "Speed", "Staff", "Cleanliness"]


def create(**data):
    return FormFieldCreate.model_validate({"question": "Rank these", "type": "ranking", "options": OPTIONS, **data})


def check(value, config=None, *, draft=False, options=OPTIONS):
    form = Form(fields=[FormField(id=1, question="Q", type="ranking", options=options, config=config)])
    validate_answer_values(form, {"1": value}, draft=draft)


def refused(value, config=None, *, draft=False) -> AppError:
    with pytest.raises(AppError) as e:
        check(value, config, draft=draft)
    return e.value


def test_a_ranking_needs_options_and_a_fitting_top_n():
    with pytest.raises(ValidationError):
        FormFieldCreate.model_validate({"question": "Q", "type": "ranking", "options": ["Only"]})
    with pytest.raises(ValidationError):
        create(config={"top_n": 5})
    assert create(config={"top_n": 2}).config == {"top_n": 2}
    with pytest.raises(ValueError):
        validate_question_config("ranking", {"top_n": 1})
    with pytest.raises(ValidationError):
        FormFieldCreate.model_validate(
            {"question": "Q", "type": "ranking", "options": [f"O{i}" for i in range(21)]}
        )


def test_the_answer_is_the_options_in_order():
    check(["Staff", "Price", "Speed", "Cleanliness"])
    check(["Staff", "Price"], {"top_n": 2})
    refused(["Staff", "Staff", "Price", "Speed"])
    refused(["Staff", "Price", "Speed", "Smell"])
    refused("Staff")
    refused(["Staff", "Price", "Speed"], {"top_n": 2})


def test_a_ranking_is_whole_when_sent():
    # every option, or the top N
    error = refused(["Staff", "Price"])
    assert error.params["problem"].code == "submissions.problem_rank_all"
    assert refused(["Staff"], {"top_n": 2}).params["problem"].code == "submissions.problem_rank_top"
    # a draft is saved half ranked
    check(["Staff"], draft=True)


def test_the_key_is_an_order_of_the_options():
    field = create(right_answer=json.dumps(["Staff", "Price", "Speed", "Cleanliness"]))
    assert json.loads(field.right_answer) == ["Staff", "Price", "Speed", "Cleanliness"]
    assert create(config={"top_n": 2}, right_answer=json.dumps(["Speed", "Staff"])).right_answer == '["Speed", "Staff"]'
    for bad in (json.dumps(["Staff", "Price"]), json.dumps(["Staff", "Staff", "Price", "Speed"]), "Staff", json.dumps(["Smell", "Staff", "Price", "Speed"])):
        with pytest.raises(ValidationError):
            create(right_answer=bad)


def ranking_exam(key, config=None):
    form = make_form(published=False, type="exam", sections=None)
    form.fields = [FormField(id=1, key="k1", question="Rank", type="ranking", options=OPTIONS, config=config,
                             right_answer=json.dumps(key), score_weight=1, order=0)]
    republish(form)
    return form


def test_a_full_ranking_earns_by_how_close_it_is():
    form = ranking_exam(["Price", "Speed", "Staff", "Cleanliness"])
    assert subs_service.grade_kind(form.fields[0]) == "key"
    assert subs_service.grade(form, {"1": ["Price", "Speed", "Staff", "Cleanliness"]}).total == 100
    # the reverse order is as far as an order can be
    assert subs_service.grade(form, {"1": ["Cleanliness", "Staff", "Speed", "Price"]}).total == 0
    # two neighbours swapped: 2 of the 8 places of distance a ranking of 4 can have
    assert subs_service.grade(form, {"1": ["Speed", "Price", "Staff", "Cleanliness"]}).total == 75


def test_a_top_n_ranking_earns_its_places_right():
    form = ranking_exam(["Price", "Speed"], {"top_n": 2})
    assert subs_service.grade(form, {"1": ["Price", "Speed"]}).total == 100
    assert subs_service.grade(form, {"1": ["Price", "Staff"]}).total == 50
    assert subs_service.grade(form, {"1": ["Speed", "Price"]}).total == 0


def test_rules_read_the_order_and_a_place():
    field = FormField(id=1, key="k1", type="ranking", options=OPTIONS)
    assert logic.answer_value(field, ["Staff", "Price"]) == ["Staff", "Price"]
    form = Form(sections=None, fields=[
        FormField(id=1, key="k1", question="Rank", type="ranking", options=OPTIONS, order=0),
        FormField(id=2, key="k2", question="Why staff?", type="text", order=1,
                  visible_if={"==": [{"var": "q.k1.0"}, "Staff"]}),
    ])
    assert 2 in logic.walk(form, {"1": ["Staff", "Price", "Speed", "Cleanliness"]}).shown
    assert 2 not in logic.walk(form, {"1": ["Price", "Staff", "Speed", "Cleanliness"]}).shown
    # a place can be read from a ranking (as a row can from a grid), not from a choice
    logic.check_rule({"==": [{"var": "q.k1.0"}, "Staff"]}, where="Why staff?",
                     readable={"k1": {"type": "ranking", "key": "k1"}}, hidden_keys=set())
    with pytest.raises(AppError):
        logic.check_rule({"==": [{"var": "q.k1.0"}, "Staff"]}, where="Why staff?",
                         readable={"k1": {"type": "single_choice", "key": "k1"}}, hidden_keys=set())


def test_results_give_each_options_average_place():
    rows = [["Staff", "Price", "Speed", "Cleanliness"], ["Price", "Staff", "Speed", "Cleanliness"], ["Staff", "Speed"]]
    summary = {r.option: r for r in ranking_summary(OPTIONS, rows)}
    assert summary["Staff"].average == 1.33  # (1 + 2 + 1) / 3, to 2 decimals
    assert summary["Staff"].first == 2
    assert summary["Cleanliness"].ranked == 2
    assert summary["Cleanliness"].average == 4
    assert summary["Price"].ranked == 2
    assert _typed("ranking", ["Staff", "Price"]) == {"value_json": ["Staff", "Price"]}
    assert results_export._answer("ranking", ["Staff", "Price"], "en") == "Staff > Price"
