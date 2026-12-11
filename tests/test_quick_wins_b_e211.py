"""E2.11 quick wins, batch B: a response limit, "None of the above", a consent
notice with the time it was accepted, and an email copy of the answers."""

import json
from pathlib import Path

import pytest

from common.errors import AppError
from modules.forms import behaviour
from modules.forms import repository as forms_repo
from modules.forms.dto import FormSettings, read_config, stored_settings
from modules.forms.model import Form
from modules.notifications import repository as notifications_repo
from modules.notifications import service as notifications
from modules.notifications.model import NotificationDelivery
from modules.notifications.templates import TEMPLATES
from modules.submissions import receipt
from modules.submissions import repository as subs_repo
from modules.submissions.answer_rules import validate_answer_values
from modules.submissions.model import Submission
from tests.conftest import employee_token, make_form, make_submission
from tests.test_form_settings_e22 import DETAILS, public_submit, questionnaire, stub_public  # noqa: F401
from tests.test_question_types import field, form_with

MESSAGES = Path(__file__).resolve().parent.parent / "common" / "i18n" / "messages"


@pytest.fixture(autouse=True)
def saved(monkeypatch):
    monkeypatch.setattr(subs_repo, "save", lambda db, s: s)


@pytest.fixture
def counted(monkeypatch):
    """Finished responses so far, and the places the form was locked."""
    state = {"count": 0, "locks": [], "order": []}

    def count(db, form_id):
        state["order"].append("count")
        return state["count"]

    def lock(db, form_id):
        state["locks"].append(form_id)
        state["order"].append("lock")

    monkeypatch.setattr(subs_repo, "count_responses", count)
    monkeypatch.setattr(forms_repo, "lock_form", lock)
    return state


def submissions_of(db):
    return [o for o in db.added if isinstance(o, Submission)]


# ── T2.11.8 response limit ───────────────────────────────────────────────────

def test_the_limit_is_stored_only_when_set_and_validated():
    assert "response_limit" not in stored_settings(FormSettings())
    assert stored_settings(FormSettings(response_limit=50))["response_limit"] == 50
    for bad in (0, -1, 1_000_001):
        with pytest.raises(ValueError):
            FormSettings(response_limit=bad)


def test_a_form_closes_when_it_has_its_responses():
    form = questionnaire(response_limit=3)
    assert behaviour.availability(form) == behaviour.OPEN
    assert behaviour.availability(form, responses=2) == behaviour.OPEN
    assert behaviour.availability(form, responses=3) == behaviour.CLOSED
    assert behaviour.availability(questionnaire(), responses=999) == behaviour.OPEN


def test_the_closed_message_wins_over_the_limit_message():
    with pytest.raises(AppError) as caught:
        behaviour.ensure_taking_responses(questionnaire(response_limit=1), prefix="submissions", responses=1)
    assert caught.value.code == "submissions.limit_reached" and caught.value.params == {"limit": 1}
    form = questionnaire(response_limit=1, closed_message="All places taken")
    with pytest.raises(AppError) as caught:
        behaviour.ensure_taking_responses(form, prefix="submissions", responses=1)
    assert caught.value.code == "forms.closed_message"
    behaviour.ensure_taking_responses(form, prefix="submissions", responses=0)


def test_a_form_that_is_closed_by_date_still_says_so():
    form = questionnaire(response_limit=1, closes_at="2020-01-01T00:00:00Z")
    with pytest.raises(AppError) as caught:
        behaviour.ensure_taking_responses(form, prefix="submissions", responses=5)
    assert caught.value.code == "submissions.closed_on"


def test_a_public_form_at_its_limit_serves_no_questions(client, stub_public, counted):  # noqa: F811
    stub_public["form"] = questionnaire(response_limit=2)
    counted["count"] = 1
    assert client.get("/public/forms/tok").json()["availability"] == "open"
    counted["count"] = 2
    body = client.get("/public/forms/tok").json()
    assert body["availability"] == "closed" and body["fields"] == []


def test_a_public_response_over_the_limit_is_refused(client, db, stub_public, counted):  # noqa: F811
    stub_public["form"] = questionnaire(response_limit=2)
    counted["count"] = 2
    res = public_submit(client, {"customer": DETAILS, "answers": {"101": "A"}})
    assert res.status_code == 409 and res.json()["error"] == "public_forms.limit_reached"
    assert not submissions_of(db)


def test_the_last_place_is_taken_under_the_forms_lock(client, db, stub_public, counted):  # noqa: F811
    stub_public["form"] = questionnaire(response_limit=2)
    counted["count"] = 1
    res = public_submit(client, {"customer": DETAILS, "answers": {"101": "A"}})
    assert res.status_code == 201, res.text
    assert counted["locks"] == [7]
    # the form is locked before the count that decides: a second request waits and sees the first
    assert counted["order"][-2:] == ["lock", "count"]


def test_the_closed_message_is_what_a_full_form_says(client, stub_public, counted):  # noqa: F811
    stub_public["form"] = questionnaire(response_limit=1, closed_message="Sold out")
    counted["count"] = 1
    res = public_submit(client, {"customer": DETAILS, "answers": {"101": "A"}})
    assert res.status_code == 409 and res.json()["error"] == "forms.closed_message"


def test_a_form_without_a_limit_never_counts_or_locks(client, stub_public, counted):  # noqa: F811
    assert public_submit(client, {"customer": DETAILS, "answers": {"101": "A"}}).status_code == 201
    assert counted["order"] == []


def test_signed_in_respondents_cant_start_or_submit_past_the_limit(client, monkeypatch, counted):
    form = questionnaire(response_limit=1)
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form)
    counted["count"] = 1
    res = client.post("/submissions/start", headers=employee_token(id=2), json={"form_id": 7})
    assert res.status_code == 409 and res.json()["error"] == "submissions.limit_reached"

    sub = make_submission(form, answers={"101": "A"})
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub)
    res = client.post("/submissions/500/submit", headers=employee_token(id=2), json={})
    assert res.status_code == 409 and res.json()["error"] == "submissions.limit_reached"
    assert counted["order"][-2:] == ["lock", "count"]
    assert sub.status == "in_progress"


def test_the_limit_closes_the_kiosk_path_too(client, db, stub_public, counted, monkeypatch):  # noqa: F811
    """A tablet's response goes through the same submit, so a full form refuses it."""
    from modules.public_api import service as public_service

    stub_public["form"] = questionnaire(response_limit=1)
    counted["count"] = 1
    from modules.public_api.dto import PublicSubmitRequest

    payload = PublicSubmitRequest(answers={"101": "A"}, customer=DETAILS)
    with pytest.raises(AppError) as caught:
        public_service.submit_public(db, token="tok", payload=payload)
    assert caught.value.code == "public_forms.limit_reached"


def test_invitations_are_not_sent_for_a_full_form(db, counted):
    from modules.customer_assignments import service as assignments

    counted["count"] = 3
    with pytest.raises(AppError) as caught:
        assignments._ensure_taking_responses(db, questionnaire(response_limit=3))
    assert caught.value.code == "customer_assignments.form_closed"
    assignments._ensure_taking_responses(db, questionnaire(response_limit=4))


# ── T2.11.9 none of the above ────────────────────────────────────────────────

OPTIONS = ["Red", "Blue", "None of the above"]
NONE = {"exclusive_option": "None of the above"}


def multi(config=None):
    return form_with(field("multi_choice", options=OPTIONS, config=config))


def test_the_exclusive_option_is_part_of_the_config_and_served():
    assert read_config("multi_choice", NONE).exclusive_option == "None of the above"
    assert read_config("multi_choice", {}).exclusive_option is None
    assert read_config("single_choice", NONE) is None  # only several-answer questions have it
    assert read_config("multi_choice", {"exclusive_option": ""}) is None


def test_the_exclusive_option_must_be_one_of_the_options(client, monkeypatch):
    monkeypatch.setattr(forms_repo, "create_form", lambda *a, **k: pytest.fail("must not be created"))
    body = {
        "name": "S", "type": "questionnaire", "submitter_type": ["customer"],
        "fields": [{"question": "Colours?", "type": "multi_choice", "options": ["Red", "Blue"],
                    "config": {"exclusive_option": "Green"}}],
    }
    res = client.post("/forms", headers=employee_token(id=1, permissions=["forms:create"]), json=body)
    assert res.status_code == 422


@pytest.mark.parametrize("answer, ok", [
    (["None of the above"], True),
    (["Red", "Blue"], True),
    (["Red", "None of the above"], False),
    ("Red,None of the above", False),
    (["None of the above", "Blue", "Red"], False),
])
def test_the_server_refuses_the_exclusive_option_with_others(answer, ok):
    form = multi(NONE)
    if ok:
        validate_answer_values(form, {"1": answer})
    else:
        with pytest.raises(AppError) as caught:
            validate_answer_values(form, {"1": answer})
        assert caught.value.params["problem"].code == "submissions.problem_options_exclusive"


def test_a_draft_is_held_to_it_too_and_other_questions_are_not():
    with pytest.raises(AppError):
        validate_answer_values(multi(NONE), {"1": ["Red", "None of the above"]}, draft=True)
    validate_answer_values(multi({}), {"1": ["Red", "None of the above"]})  # no exclusive option set


def test_a_public_response_with_it_and_another_option_is_refused(client, db, stub_public):  # noqa: F811
    form = questionnaire()
    form.fields[0].type = "multi_choice"
    form.fields[0].options = OPTIONS
    form.fields[0].right_answer = None
    form.fields[0].config = NONE
    from tests.conftest import republish

    republish(form)
    stub_public["form"] = form
    res = public_submit(client, {"customer": DETAILS, "answers": {"101": ["Red", "None of the above"]}})
    assert res.status_code == 422, res.text
    assert not submissions_of(db)
    res = public_submit(client, {"customer": DETAILS, "answers": {"101": ["None of the above"]}}, ip="203.0.113.10")
    assert res.status_code == 201, res.text


# ── T2.11.10 consent ─────────────────────────────────────────────────────────

NOTICE = {"text": "We keep your answers for a year.", "required": True}


def test_consent_is_validated_and_stored_only_when_set():
    assert "consent" not in stored_settings(FormSettings())
    assert stored_settings(FormSettings(consent={"text": "  Hello "}))["consent"] == {"text": "Hello", "required": True}
    for bad in ({"text": "  "}, {"text": ""}, {"text": "x" * 2001}, {"text": "x", "extra": 1}):
        with pytest.raises(ValueError):
            FormSettings(consent=bad)


def test_the_public_form_serves_the_notice(client, stub_public):  # noqa: F811
    assert client.get("/public/forms/tok").json()["consent"] is None
    stub_public["form"] = questionnaire(consent=NOTICE)
    assert client.get("/public/forms/tok").json()["consent"] == NOTICE


def test_a_required_notice_must_be_ticked(client, db, stub_public):  # noqa: F811
    stub_public["form"] = questionnaire(consent=NOTICE)
    res = public_submit(client, {"customer": DETAILS, "answers": {"101": "A"}})
    assert res.status_code == 422 and res.json()["error"] == "public_forms.consent_required"
    assert not submissions_of(db)
    res = public_submit(client, {"customer": DETAILS, "answers": {"101": "A"}, "consent": False})
    assert res.status_code == 422


def test_the_time_it_was_ticked_is_kept_with_the_response(client, db, stub_public):  # noqa: F811
    stub_public["form"] = questionnaire(consent=NOTICE)
    res = public_submit(client, {"customer": DETAILS, "answers": {"101": "A"}, "consent": True})
    assert res.status_code == 201, res.text
    (sub,) = submissions_of(db)
    assert sub.consent_accepted_at is not None and sub.consent_accepted_at.tzinfo is not None


def test_an_optional_notice_can_be_left_and_a_form_without_one_keeps_nothing(client, db, stub_public):  # noqa: F811
    stub_public["form"] = questionnaire(consent={"text": "Maybe", "required": False})
    assert public_submit(client, {"customer": DETAILS, "answers": {"101": "A"}}).status_code == 201
    stub_public["form"] = questionnaire()
    res = public_submit(client, {"customer": DETAILS, "answers": {"101": "A"}, "consent": True}, ip="203.0.113.10")
    assert res.status_code == 201
    assert [s.consent_accepted_at for s in submissions_of(db)] == [None, None]


def test_signed_in_respondents_need_the_tick_too(client, db, monkeypatch):
    form = questionnaire(consent=NOTICE)
    monkeypatch.setattr(forms_repo, "get_form", lambda d, fid: form)
    sub = make_submission(form, answers={"101": "A"})
    monkeypatch.setattr(subs_repo, "get_submission", lambda d, sid: sub)
    res = client.post("/submissions/500/submit", headers=employee_token(id=2), json={})
    assert res.status_code == 422 and res.json()["error"] == "submissions.consent_required"
    assert sub.status == "in_progress"
    res = client.post("/submissions/500/submit", headers=employee_token(id=2), json={"consent": True})
    assert res.status_code == 200, res.text
    assert sub.consent_accepted_at is not None


def test_the_signed_in_form_serves_the_notice(client, monkeypatch):
    form = questionnaire(consent=NOTICE, email_receipt=True)
    sub = make_submission(form)
    monkeypatch.setattr(subs_repo, "get_submission", lambda d, sid: sub)
    body = client.get("/submissions/500/form", headers=employee_token(id=2)).json()
    assert body["consent"] == NOTICE and body["email_receipt"] is True


# ── T2.11.11 email receipt ───────────────────────────────────────────────────

@pytest.fixture
def mail(monkeypatch):
    state = {"recent": 0, "enabled": True}
    monkeypatch.setattr(notifications, "channel_enabled", lambda channel: state["enabled"])
    monkeypatch.setattr(notifications_repo, "count_recent_to", lambda db, **kw: state["recent"])
    return state


def receipts(db):
    return [o for o in db.added if isinstance(o, NotificationDelivery) and o.template == "form.receipt"]


def test_a_respondent_gets_a_copy_of_their_answers(client, db, stub_public, mail):  # noqa: F811
    stub_public["form"] = questionnaire(email_receipt=True)
    res = public_submit(client, {"customer": DETAILS, "answers": {"101": "A", "102": "Because"}, "locale": "ar"})
    assert res.status_code == 201, res.text
    (row,) = receipts(db)
    assert (row.address, row.channel, row.organisation_id, row.locale) == ("ann@acme.io", "email", 10, "ar")
    assert row.params["name"] == "Ann"
    assert row.params["answers"] == "Pick A: A\nExplain: Because"
    assert "form.receipt" in TEMPLATES and set(TEMPLATES["form.receipt"]) == {"en", "ar"}


def test_no_copy_unless_the_form_sends_one(client, db, stub_public, mail):  # noqa: F811
    assert public_submit(client, {"customer": DETAILS, "answers": {"101": "A"}}).status_code == 201
    assert not receipts(db)


def test_an_anonymous_form_sends_no_copy(client, db, stub_public, mail):  # noqa: F811
    stub_public["form"] = questionnaire(email_receipt=True, anonymous=True)
    res = public_submit(client, {"answers": {"101": "A"}, "device_id": "device-12345"})
    assert res.status_code == 201, res.text
    assert not receipts(db)


def test_an_exam_never_sends_its_answers(db):
    exam = make_form()  # an exam
    exam.settings = {"email_receipt": True}
    assert receipt.wanted(exam) is False
    assert receipt.queue(db, live=exam, answered=exam, answers={"101": "A"}, email="a@b.io", name="A") is False


def test_hidden_answers_and_the_answer_key_stay_out(db, mail):
    form = questionnaire(email_receipt=True)
    form.fields[0].type = "multi_choice"
    lines = receipt.lines(form, {"101": "A", "999": "secret", "102": ""})
    assert lines == ["Pick A: A"]
    assert "Because of physics" not in "".join(lines)  # question 102's right answer
    assert receipt.queue(db, live=form, answered=form, answers={"101": "A", "102": "x"}, email="a@b.io", name="A")
    (row,) = receipts(db)
    assert "Because of physics" not in json.dumps(row.params)


def test_answers_skipped_by_a_path_are_not_in_the_copy(client, db, stub_public, mail):  # noqa: F811
    # 102 is in section 2, which a respondent whose route ends at section 1 never reaches
    form = questionnaire(email_receipt=True)
    form.sections[0]["next_section_id"] = "end"
    from tests.conftest import republish

    republish(form)
    stub_public["form"] = form
    res = public_submit(client, {"customer": DETAILS, "answers": {"101": "A", "102": "never seen"}})
    assert res.status_code == 201, res.text
    (row,) = receipts(db)
    assert row.params["answers"] == "Pick A: A"


def test_rate_limited_per_address_and_form(db, mail):
    form = questionnaire(email_receipt=True)
    mail["recent"] = receipt.MAX_PER_ADDRESS_PER_HOUR
    assert receipt.queue(db, live=form, answered=form, answers={"101": "A"}, email="a@b.io", name="A") is False
    mail["recent"] = receipt.MAX_PER_ADDRESS_PER_HOUR - 1
    assert receipt.queue(db, live=form, answered=form, answers={"101": "A"}, email="a@b.io", name="A") is True


def test_no_address_email_off_or_nothing_answered_sends_nothing(db, mail):
    form = questionnaire(email_receipt=True)
    assert receipt.queue(db, live=form, answered=form, answers={"101": "A"}, email="  ", name="A") is False
    assert receipt.queue(db, live=form, answered=form, answers={}, email="a@b.io", name="A") is False
    mail["enabled"] = False
    assert receipt.queue(db, live=form, answered=form, answers={"101": "A"}, email="a@b.io", name="A") is False
    assert not receipts(db)


def test_a_failing_receipt_never_fails_the_response(db, mail, monkeypatch):
    form = questionnaire(email_receipt=True)

    def boom(*a, **k):
        raise RuntimeError("mail queue down")

    monkeypatch.setattr(notifications, "queue_direct", boom)
    assert receipt.queue(db, live=form, answered=form, answers={"101": "A"}, email="a@b.io", name="A") is False


def test_the_copy_is_in_the_forms_language_when_it_sets_one(db, mail):
    form = questionnaire(email_receipt=True, language="ar")
    receipt.queue(db, live=form, answered=form, answers={"101": "A"}, email="a@b.io", name="A", locale="en")
    assert receipts(db)[0].locale == "ar"


def test_a_signed_in_respondent_gets_a_copy_at_their_own_address(client, db, monkeypatch, mail):
    from modules.employees.model import Employee

    form = questionnaire(email_receipt=True)
    sub = make_submission(form, answers={"101": "A"})
    sub.employee = Employee(id=2, organisation_id=10, first_name="Sam", last_name="Lee", email="sam@acme.io")
    monkeypatch.setattr(subs_repo, "get_submission", lambda d, sid: sub)
    res = client.post("/submissions/500/submit", headers=employee_token(id=2), json={"locale": "en"})
    assert res.status_code == 200, res.text
    (row,) = receipts(db)
    assert row.address == "sam@acme.io" and row.organisation_id == 10


# ── words ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("module, keys", [
    ("public_forms", ("limit_reached", "consent_required")),
    ("submissions", ("limit_reached", "consent_required", "problem_options_exclusive")),
])
def test_the_new_messages_exist_in_both_languages(module, keys):
    for lang in ("en", "ar"):
        messages = json.loads((MESSAGES / lang / f"{module}.json").read_text(encoding="utf-8"))
        assert all(messages.get(k) for k in keys)
