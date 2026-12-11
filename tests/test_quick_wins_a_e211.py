"""E2.11 quick wins, batch A: OMR and decimals on currency questions, hiding
question numbers, an ending that sends respondents on to another form of the
same organisation, and the points behind the average score."""

import pytest

from common.errors import AppError
from modules.forms import repository as forms_repo
from modules.forms import service as forms_service
from modules.forms.dto import (
    CurrencyConfig,
    EndingScreen,
    FormSettings,
    currency_decimals,
    read_config,
    stored_settings,
)
from modules.forms.model import Form, FormField
from modules.results import repository as results_repo
from modules.submissions.answer_rules import validate_answer_values
from tests.conftest import employee_token, make_form
from tests.test_form_settings_e22 import DETAILS, public_submit, questionnaire, stub_public  # noqa: F401
from tests.test_question_types import form_with, field


def money(config):
    return form_with(field("currency", config=config))


# ── T2.11.1 currency ─────────────────────────────────────────────────────────

def test_omr_is_a_currency_and_has_three_decimals_by_default():
    assert CurrencyConfig(currency="OMR").currency == "OMR"
    assert currency_decimals("OMR") == 3 and currency_decimals("USD") == 2
    assert currency_decimals("OMR", 1) == 1 and currency_decimals("USD", 0) == 0


@pytest.mark.parametrize("config", [{"currency": "XYZ"}, {"decimals": 4}, {"decimals": -1}])
def test_bad_currency_settings_are_refused(config):
    assert read_config("currency", config) is None


@pytest.mark.parametrize("config, good, bad", [
    ({"currency": "OMR"}, [12, 12.5, 12.123], [12.1234]),
    ({"currency": "USD"}, [12, 12.25], [12.123]),
    ({"currency": "OMR", "decimals": 2}, [12.25], [12.125]),
    ({"currency": "USD", "decimals": 0}, [12], [12.5]),
])
def test_amounts_follow_the_decimals_of_the_question(config, good, bad):
    form = money(config)
    for value in good:
        validate_answer_values(form, {"1": value})
    for value in bad:
        with pytest.raises(AppError) as err:
            validate_answer_values(form, {"1": value})
        assert err.value.params["problem"].params == {"max": currency_decimals(config["currency"], config.get("decimals"))}


def test_the_decimals_message_names_the_number_in_both_languages():
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "common" / "i18n" / "messages"
    for lang in ("en", "ar"):
        text = json.loads((root / lang / "submissions.json").read_text(encoding="utf-8"))["problem_decimals"]
        assert "{max}" in text


# ── T2.11.2 question numbers ─────────────────────────────────────────────────

def test_numbers_are_shown_unless_hidden():
    assert FormSettings().hide_question_numbers is False
    assert "hide_question_numbers" not in stored_settings(FormSettings())
    assert stored_settings(FormSettings(hide_question_numbers=True))["hide_question_numbers"] is True


def test_the_public_form_says_whether_to_hide_numbers(client, stub_public):  # noqa: F811
    assert client.get("/public/forms/tok").json()["hide_question_numbers"] is False
    stub_public["form"] = questionnaire(hide_question_numbers=True)
    assert client.get("/public/forms/tok").json()["hide_question_numbers"] is True


def test_the_switch_is_validated_as_a_boolean(client, monkeypatch):
    form = make_form(is_active=False)
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form)
    monkeypatch.setattr(forms_repo, "form_has_submissions", lambda db, fid: False)
    res = client.patch("/forms/7", headers=employee_token(id=1), json={"settings": {"hide_question_numbers": "maybe"}})
    assert res.status_code == 422
    res = client.patch("/forms/7", headers=employee_token(id=1), json={"settings": {"hide_question_numbers": True}})
    assert res.status_code == 200, res.text
    assert form.settings["hide_question_numbers"] is True


# ── T2.11.6 an ending sends on to another form ───────────────────────────────

def target(id=8, organisation_id=10, token="next-tok"):
    return Form(id=id, name="Follow-up", type="questionnaire", is_active=True, is_archived=False,
                submitter_type=["customer"], organisation_id=organisation_id, public_token=token,
                current_version_id=3, settings={})


def test_an_ending_goes_to_a_link_or_a_form_not_both():
    EndingScreen(id=1, title="Next", next_form_id=8)
    EndingScreen(id=1, title="Next", redirect_url="https://acme.example")
    with pytest.raises(ValueError):
        EndingScreen(id=1, title="Next", next_form_id=8, redirect_url="https://acme.example")
    with pytest.raises(ValueError):
        EndingScreen(id=1, title="Next", next_form_id=0)


@pytest.fixture
def editable(monkeypatch):
    form = make_form(is_active=False)
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form)
    monkeypatch.setattr(forms_repo, "form_has_submissions", lambda db, fid: False)
    return form


def patch_endings(client, next_form_id):
    return client.patch("/forms/7", headers=employee_token(id=1),
                        json={"settings": {"endings": [{"id": 1, "title": "On", "next_form_id": next_form_id}]}})


def test_saving_checks_the_target_in_the_callers_organisation(client, editable, monkeypatch):
    seen = []

    def live(db, form_id, organisation_id):
        seen.append((form_id, organisation_id))
        return target(form_id, 10) if organisation_id == 10 and form_id == 8 else None

    monkeypatch.setattr(forms_repo, "get_live_public_form", live)
    assert patch_endings(client, 8).status_code == 200
    assert editable.settings["endings"][0]["next_form_id"] == 8
    # another organisation's form (id 9), or none at all, is refused the same way
    res = patch_endings(client, 9)
    assert res.status_code == 422 and res.json()["error"] == "forms.ending_next_form_unknown"
    assert seen == [(8, 10), (9, 10)]  # always the organisation of the token


def test_an_ending_cant_send_people_back_to_the_same_form(client, editable, monkeypatch):
    monkeypatch.setattr(forms_repo, "get_live_public_form", lambda db, fid, org: target(fid))
    res = patch_endings(client, 7)
    assert res.status_code == 422 and res.json()["error"] == "forms.ending_next_form_self"


def test_an_unpublished_or_private_target_is_refused(client, editable, monkeypatch):
    # the repository only returns published, active forms that have a public link
    monkeypatch.setattr(forms_repo, "get_live_public_form", lambda db, fid, org: None)
    assert patch_endings(client, 8).status_code == 422


def test_the_target_is_checked_again_when_the_ending_is_served(db, monkeypatch):
    form = make_form()
    ending = EndingScreen(id=1, title="On", next_form_id=8)
    monkeypatch.setattr(forms_repo, "get_live_public_form", lambda d, fid, org: target(fid, org))
    assert forms_service.next_form_token(db, form, ending) == "next-tok"
    # it has since been unpublished, revoked or deleted: the ending just shows
    monkeypatch.setattr(forms_repo, "get_live_public_form", lambda d, fid, org: None)
    assert forms_service.next_form_token(db, form, ending) is None
    assert forms_service.ending_read(db, form, ending).next_form_token is None
    assert forms_service.ending_read(db, form, None) is None


def test_a_form_of_another_organisation_never_gives_its_token(db, monkeypatch):
    form = make_form(organisation_id=10)
    ending = EndingScreen(id=1, title="On", next_form_id=8)
    asked = []

    def live(d, fid, org):
        asked.append(org)
        return target(fid, 20) if org == 20 else None

    monkeypatch.setattr(forms_repo, "get_live_public_form", live)
    assert forms_service.next_form_token(db, form, ending) is None
    assert asked == [10]


def test_a_public_submission_carries_the_next_forms_link(client, stub_public, monkeypatch):  # noqa: F811
    stub_public["form"] = questionnaire(endings=[{"id": 1, "title": "On", "next_form_id": 8}])
    monkeypatch.setattr(forms_repo, "get_live_public_form", lambda d, fid, org: target(fid, org))
    res = public_submit(client, {"customer": DETAILS, "answers": {"101": "A"}})
    assert res.status_code == 201, res.text
    assert res.json()["ending"]["next_form_token"] == "next-tok"
    monkeypatch.setattr(forms_repo, "get_live_public_form", lambda d, fid, org: None)
    res = public_submit(client, {"customer": DETAILS, "answers": {"101": "A"}}, ip="203.0.113.10")
    assert res.status_code == 201, res.text
    assert not res.json()["ending"].get("next_form_token")


# ── T2.11.4 points and percent ───────────────────────────────────────────────

def test_the_overview_gives_points_next_to_the_percent(client, monkeypatch):
    form = make_form(type="questionnaire")
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form if fid == 7 else None)
    row = {"in_progress": 0, "submitted": 4, "late": 0, "expired": 0, "scored": 4, "avg_score": 82.5,
           "avg_points": 6.6, "avg_max_points": 8.0, "timed": 0}
    monkeypatch.setattr(results_repo, "overview", lambda db, **kw: row)
    monkeypatch.setattr(results_repo, "aggregate", lambda db, **kw: ([], False))
    monkeypatch.setattr(forms_repo, "list_versions", lambda db, fid: [])
    res = client.post("/results/overview", headers=employee_token(id=9, is_admin=True), json={"form_id": 7})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["average_score"] == 82.5 and body["average_points"] == 6.6 and body["average_max_points"] == 8.0
    row.pop("avg_points"), row.pop("avg_max_points")
    body = client.post("/results/overview", headers=employee_token(id=9, is_admin=True), json={"form_id": 7}).json()
    assert body["average_points"] is None and body["average_max_points"] is None
