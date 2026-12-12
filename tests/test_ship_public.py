"""Ship review, area "public": what an anonymous visitor or a customer with a
link can do. Tests that pass lock in behaviour that had no test; tests marked
xfail(strict) expose a real defect and flip red once it is fixed."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from common.errors import AppError
from common.services import safe_http
from modules.customers import repository as customers_repo
from modules.customers.model import Customer
from modules.files.purposes import PURPOSES, type_allowed
from modules.forms import behaviour
from modules.forms import repository as forms_repo
from modules.forms.model import FormField
from modules.submissions import repository as subs_repo
from modules.submissions.answer_rules import as_number
from modules.submissions.model import Submission
from tests.conftest import make_form, make_submission, republish

DETAILS = {"email": "ann@acme.io", "first_name": "Ann", "last_name": "Lee"}
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def questionnaire(monkeypatch, *, token="tok", **overrides):
    overrides.setdefault("max_attempts", None)
    form = make_form(type="questionnaire", **overrides)
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda db, t: form if t == token else None)
    monkeypatch.setattr(subs_repo, "count_finalized_attempts", lambda db, **kw: 0)
    monkeypatch.setattr(customers_repo, "get_by_email", lambda db, **kw: None)
    return form


def submit(client, answers, **extra):
    return client.post("/public/forms/tok/submit", json={"customer": DETAILS, "answers": answers, **extra})


def stored(db):
    return next(o for o in db.added if isinstance(o, Submission))


# --- what is served and what is refused (passing) --------------------------------


def test_public_form_never_carries_answer_keys_or_scoring(client, monkeypatch):
    form = questionnaire(monkeypatch, scoring={"enabled": True, "pass_mark": 60})
    res = client.get("/public/forms/tok")
    assert res.status_code == 200
    text = res.text
    for secret in ("Because of physics", "right_answer", "score_weight", "pass_mark", "scoring"):
        assert secret not in text, secret
    assert form.fields[0].right_answer == "A"


@pytest.mark.parametrize("token", ["nope", "x" * 600, "a%20b", "é"])
def test_unknown_tokens_are_a_plain_404(client, monkeypatch, token):
    questionnaire(monkeypatch)
    res = client.get(f"/public/forms/{token}")
    assert res.status_code == 404 and res.json()["error"] == "forms.not_found"


def test_exams_and_employee_only_forms_have_no_public_link(client, monkeypatch):
    form = make_form(type="exam")
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda db, t: form)
    assert client.get("/public/forms/tok").status_code == 403
    form = make_form(type="questionnaire", submitter_type=["employee"])
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda db, t: form)
    assert client.get("/public/forms/tok").status_code == 403


@pytest.mark.parametrize("overrides", [{"is_active": False}, {"is_archived": True}])
def test_closed_forms_take_nothing(client, db, monkeypatch, overrides):
    questionnaire(monkeypatch, **overrides)
    res = submit(client, {"101": "A"})
    assert res.status_code == 409 and res.json()["error"] == "public_forms.closed"
    assert db.added == [] and db.commits == 0


def test_outside_its_dates_a_form_serves_no_questions_and_takes_nothing(client, db, monkeypatch):
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    questionnaire(monkeypatch, settings={"closes_at": past})
    res = client.get("/public/forms/tok")
    assert res.json()["availability"] == "closed" and res.json()["fields"] == []
    assert submit(client, {"101": "A"}).status_code == 409
    assert db.added == []


def test_a_question_hidden_by_logic_keeps_no_answer(client, db, monkeypatch):
    form = questionnaire(monkeypatch)
    form.fields[0].key = "pick"
    form.fields[1].visible_if = {"==": [{"var": "q.pick"}, "B"]}
    republish(form)
    res = submit(client, {"101": "A", "102": "SECRET-HIDDEN"})
    assert res.status_code == 201
    assert stored(db).answers == {"101": "A"}


def test_tampered_score_and_status_fields_are_ignored(client, db, monkeypatch):
    questionnaire(monkeypatch)
    res = submit(client, {"101": "A", "score": 100}, score=100, status="graded", user_id=1, attempt_number=0)
    assert res.status_code == 201
    row = stored(db)
    assert row.status == "submitted" and row.user_id is None and row.attempt_number == 1
    assert row.answers == {"101": "A"}


def test_resume_and_edit_links_are_bound_to_their_purpose_and_form(client, monkeypatch):
    form = questionnaire(monkeypatch, settings={"allow_resume": True, "edit_window_minutes": 30})
    draft = make_submission(form, id=600, user_id=None, started_at=NOW)
    sent = make_submission(form, id=601, user_id=None, status="submitted", submitted_at=NOW)
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: {600: draft, 601: sent}.get(sid))
    resume, edit = behaviour.resume_token(draft), behaviour.edit_token(sent)
    assert client.get(f"/public/forms/tok/drafts/{edit}").status_code == 404
    assert client.get(f"/public/forms/tok/responses/{resume}").status_code == 404
    for forged in ("600.AAAA", "601." + resume.split(".", 1)[1], "1.2", "-1.x", "99999999999.x"):
        assert client.get(f"/public/forms/tok/drafts/{forged}").status_code == 404, forged
    # a draft of another form never opens through this form's link
    other = make_submission(make_form(id=8, type="questionnaire"), id=602, user_id=None, started_at=NOW)
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: other)
    assert client.get(f"/public/forms/tok/drafts/{behaviour.resume_token(other)}").status_code == 404


def test_an_employees_own_draft_never_opens_through_a_public_resume_link(client, monkeypatch):
    form = questionnaire(monkeypatch, settings={"allow_resume": True})
    mine = make_submission(form, id=700, user_id=2, started_at=NOW)  # a signed-in employee's
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: mine)
    assert client.get(f"/public/forms/tok/drafts/{behaviour.resume_token(mine)}").status_code == 404


def test_customers_are_only_matched_in_the_forms_organisation(client, db, monkeypatch):
    questionnaire(monkeypatch)
    seen = []
    monkeypatch.setattr(customers_repo, "get_by_email", lambda db, *, organisation_id, email: seen.append(organisation_id))
    assert submit(client, {"101": "A"}).status_code == 201
    assert seen and set(seen) == {10}
    assert [o.organisation_id for o in db.added if isinstance(o, Customer)] == [10]


# --- uploads and outbound urls (passing) -----------------------------------------


@pytest.mark.parametrize("ct", [
    "image/svg+xml", "text/html", "application/xhtml+xml", "text/javascript", "application/javascript",
    "application/x-msdownload", "application/x-sh",
])
def test_scriptable_types_are_never_accepted_for_public_uploads(ct):
    purpose = PURPOSES["form_answer"]
    assert purpose.public
    assert not type_allowed(ct, purpose.allowed_types)
    assert not type_allowed(ct, ("*/*",))
    assert not type_allowed(ct, ("image/*",))


@pytest.mark.parametrize("host", [
    "127.0.0.1", "10.0.0.5", "192.168.1.1", "172.16.0.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
    "::1", "fd00::1", "fe80::1", "::ffff:127.0.0.1", "224.0.0.1",
])
def test_internal_addresses_are_not_public(host):
    assert not safe_http._is_public(host)


@pytest.mark.parametrize("url, code", [
    ("https://127.0.0.1", "private_address"),
    ("https://[::1]/x", "private_address"),
    ("https://169.254.169.254/latest/meta-data", "private_address"),
    ("http://example.com", "https_only"),
    ("https://user:pw@example.com", "credentials_in_url"),
    ("file:///etc/passwd", "invalid_url"),
    ("gopher://x", "invalid_url"),
])
def test_urls_an_admin_types_cannot_reach_the_internal_network(url, code):
    with pytest.raises(safe_http.UnsafeUrl) as caught:
        safe_http.check_url(url)
    assert caught.value.code == code


# --- defects (xfail until fixed) --------------------------------------------------


def with_number_question(form):
    form.fields.append(FormField(
        id=103, key="k103", question="How many", type="number", options=None, right_answer=None,
        order=2, help_text=None, is_required=False, score_weight=0.0, section_id=None, branching=None,
        config=None,
    ))
    republish(form)


def test_a_huge_whole_number_is_not_a_crash():
    assert as_number(10**400) is None


def test_an_absurdly_large_number_answer_is_refused(client, monkeypatch):
    form = questionnaire(monkeypatch)
    with_number_question(form)
    assert submit(client, {"101": "A", "103": 1e308}).status_code == 422


def test_a_nul_character_in_an_answer_is_a_422_not_a_crash(client, monkeypatch):
    questionnaire(monkeypatch)
    res = submit(client, {"101": "A", "102": "a\u0000b"})
    assert res.status_code == 422


def test_a_lone_surrogate_in_an_answer_is_a_422_not_a_crash(client, monkeypatch):
    questionnaire(monkeypatch)
    res = client.post(
        "/public/forms/tok/submit",
        content='{"customer":{"email":"a@b.io","first_name":"A","last_name":"B"},"answers":{"101":"A","102":"\\ud800"}}',
        headers={"Content-Type": "application/json"},
    )
    assert res.status_code == 422


@pytest.mark.parametrize("field", ["first_name", "last_name", "phone"])
def test_a_nul_character_in_the_customers_details_is_a_422(client, monkeypatch, field):
    questionnaire(monkeypatch)
    res = client.post("/public/forms/tok/submit", json={
        "customer": {**DETAILS, field: "1\u00002"}, "answers": {"101": "A"},
    })
    assert res.status_code == 422


def test_a_nul_in_the_link_token_never_reaches_the_database(client, monkeypatch):
    queried = []

    def lookup(db, token):
        queried.append(token)
        return None

    monkeypatch.setattr(forms_repo, "get_form_by_token", lookup)
    res = client.get("/public/forms/a%00b")
    assert res.status_code == 404
    assert not any("\x00" in t for t in queried)


def test_anonymous_one_response_form_needs_a_device_id_to_save_a_draft(client, monkeypatch):
    questionnaire(monkeypatch, settings={"anonymous": True, "one_response_per_person": True, "allow_resume": True})
    res = client.post("/public/forms/tok/drafts", json={"answers": {"101": "A"}})
    assert res.status_code == 422


def test_two_drafts_without_a_device_id_do_not_become_two_people(client, db, monkeypatch):
    form = questionnaire(monkeypatch, settings={"anonymous": True, "one_response_per_person": True, "allow_resume": True})
    keys = []
    for _ in range(2):
        res = client.post("/public/forms/tok/drafts", json={"answers": {"101": "A"}})
        if res.status_code == 201:
            keys.append([o for o in db.added if isinstance(o, Submission)][-1].respondent_key)
    # either refused, or tied to the same (unknown) person
    assert len(keys) < 2 or keys[0] == keys[1]
    assert form.id == 7


@pytest.mark.parametrize("settings", [
    {"closes_at": "2000-01-01T00:00:00Z"},
    {"opens_at": "2099-01-01T00:00:00Z"},
])
def test_no_upload_slot_is_given_outside_the_forms_dates(client, monkeypatch, settings):
    from modules.files import controller as files_controller

    questionnaire(monkeypatch, settings=settings)
    started = []
    monkeypatch.setattr(files_controller, "start_public_upload", lambda db, form_id, payload: started.append(form_id))
    client.post("/public/forms/tok/uploads", json={"field_id": 101, "name": "a.png", "content_type": "image/png", "size": 10})
    assert started == []
