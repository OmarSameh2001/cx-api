"""E2.8, T2.8.1: the language a form's public page is shown in, and phone
numbers typed with an Arabic keyboard."""

import pytest

from common.i18n.locales import LOCALES
from modules.forms import repository as forms_repo
from modules.forms.dto import FormLanguage, FormSettings, stored_settings
from modules.submissions import service as subs_service
from modules.submissions.answer_rules import plain_digits
from modules.submissions.model import Submission
from tests.conftest import employee_token, republish
from tests.test_form_settings_e22 import DETAILS, public_submit, questionnaire, stub_public, with_settings  # noqa: F401
from tests.test_scoring import q


# ── the form's language ───────────────────────────────────────────────────────

def test_the_languages_are_the_ones_the_app_speaks():
    assert set(FormLanguage.__args__) == {"auto", *LOCALES}


def test_the_language_is_stored_only_when_set():
    assert "language" not in stored_settings(FormSettings())
    assert stored_settings(FormSettings(language="ar"))["language"] == "ar"


def test_the_public_page_is_told_its_language(client, stub_public):  # noqa: F811
    assert client.get("/public/forms/tok").json()["language"] == "auto"
    stub_public["form"] = questionnaire(language="ar")
    assert client.get("/public/forms/tok").json()["language"] == "ar"


def test_a_closed_form_says_so_in_its_language(client, stub_public):  # noqa: F811
    stub_public["form"] = questionnaire(language="ar", closes_at="2026-01-01T00:00:00Z")
    body = client.get("/public/forms/tok").json()
    assert (body["availability"], body["language"], body["fields"]) == ("closed", "ar", [])


@pytest.mark.parametrize("language", ["fr", "AR", "", None, 1])
def test_a_language_the_app_doesnt_speak_is_refused(client, monkeypatch, language):
    monkeypatch.setattr(forms_repo, "create_form", lambda *a, **k: pytest.fail("must not be created"))
    res = client.post("/forms", headers=employee_token(id=1, permissions=["forms:create"]), json={
        "name": "S", "type": "questionnaire", "submitter_type": ["customer"],
        "settings": {"language": language}, "fields": [{"question": "Q", "type": "text"}],
    })
    assert res.status_code == 422, res.text


def test_another_organisation_cant_set_it(client, monkeypatch):
    form = with_settings(questionnaire(), language="en")
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form)
    other = employee_token(id=77, organisation_id=99, permissions=["forms:create", "forms:update"])
    res = client.patch("/forms/7", headers=other, json={"settings": {"language": "ar"}})
    assert res.status_code == 404 and form.settings["language"] == "en"


# ── Arabic digits ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("typed, stored", [
    ("٠١٠١٢٣٤٥٦٧٨", "01012345678"),
    ("+٩٦٦ ٥٠ ١٢٣ ٤٥٦٧", "+966 50 123 4567"),
    ("۰۱۲۳", "0123"),                       # Persian
    ("‪+20 100 123‬", "+20 100 123"),  # pasted with direction marks
    ("+20 (100) 123-4567", "+20 (100) 123-4567"),
])
def test_phone_digits_become_plain(typed, stored):
    assert plain_digits(typed) == stored


@pytest.fixture
def phone_form(stub_public):  # noqa: F811
    form = questionnaire()
    form.sections = None
    form.fields = [q(201, "phone_number", weight=0), q(202, "text", weight=0)]
    republish(form)
    stub_public["form"] = form
    return form


def answers_of(db):
    [sub] = [o for o in db.added if isinstance(o, Submission)]
    return sub


def test_a_phone_answer_in_arabic_digits_is_taken_and_stored_plain(client, db, phone_form):
    res = public_submit(client, {
        "customer": {**DETAILS, "phone": "٠١٠٠١٢٣٤٥٦٧"}, "answers": {"201": "+٢٠ ١٠٠ ١٢٣ ٤٥٦٧", "202": "١٤ يوما"},
    })
    assert res.status_code == 201, res.text
    sub = answers_of(db)
    # words keep the digits they were typed with
    assert sub.answers == {"201": "+20 100 123 4567", "202": "١٤ يوما"}
    assert sub.contact["phone"] == "01001234567"


@pytest.mark.parametrize("bad", ["call me", "١٢", "هاتف ٠١٠٠١٢٣", "²³¹²³", "٠" * 40])
def test_what_isnt_a_phone_number_is_still_refused(client, db, phone_form, bad):
    res = public_submit(client, {"customer": DETAILS, "answers": {"201": bad}})
    assert res.status_code == 422, res.text
    assert not [o for o in db.added if isinstance(o, Submission)]


def test_an_odd_value_for_a_phone_is_refused_not_a_crash(client, phone_form):
    for value in (5, {"a": 1}, ["٠١٠"]):
        assert public_submit(client, {"customer": DETAILS, "answers": {"201": value}}).status_code == 422


def test_pruning_tidies_only_phone_answers(phone_form):
    path = subs_service.path_of(phone_form, {})
    out = subs_service._prune_to_path(phone_form, {"201": "٠١٠", "202": "٠١٠", "999": "x"}, path)
    assert out == {"201": "010", "202": "٠١٠"}
