"""E2.9: what the end-to-end tests found. Answer errors in the respondent's
language, drafts that come back whole and forget what was cleared, choices
that hold commas, questions in the order people meet them, expired exam
attempts, requests that take turns, and what a form offers at a given time."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from common import i18n
from common.errors import AppError
from modules.customer_assignments import repository as assignments_repo
from modules.customers import repository as customers_repo
from modules.customers.model import Customer
from modules.forms import behaviour, logic
from modules.forms import repository as forms_repo
from modules.forms.dto import FormFieldCreate, split_choices
from modules.forms.model import FormField
from modules.results import repository as results_repo
from modules.submissions import answer_rules, service
from modules.submissions import repository as subs_repo
from tests.conftest import employee_token, make_form, make_submission, republish

NOW = datetime.now(timezone.utc)
DETAILS = {"email": "ann@acme.io", "first_name": "Ann", "last_name": "Lee"}


def field(type_, **kw):
    return FormField(**{"id": 9, "key": "k9", "question": "How many?", "type": type_, "options": None, "order": 0,
                        "is_required": False, "score_weight": 0.0, "config": None, **kw})


# ── answer errors, in the respondent's language ──────────────────────────────

BAD = [
    (field("number"), "x", "problem_number"),
    (field("number", config={"min": 5}), 4, "problem_min"),
    (field("number", config={"max": 5}), 6, "problem_max"),
    (field("number", config={"integer_only": True}), 1.5, "problem_whole"),
    (field("currency"), 1.999, "problem_decimals"),
    (field("currency"), -1, "problem_min"),
    (field("slider", config={"min": 0, "max": 10, "step": 2}), 3, "problem_step"),
    (field("scale"), 9, "problem_point"),
    (field("nps"), 11, "problem_point"),
    (field("rating"), 0, "problem_point"),
    (field("single_choice", options=["A", "B"]), "C", "problem_option"),
    (field("multi_choice", options=["A", "B"]), ["A", "C"], "problem_options_distinct"),
    (field("multi_choice", options=["A", "B"]), 7, "problem_options_list"),
    (field("boolean"), "maybe", "problem_boolean"),
    (field("likert", config={"rows": ["R"], "columns": ["A", "B"]}), {"R": "C"}, "problem_grid_columns"),
    (field("likert", config={"rows": ["R"], "columns": ["A", "B"]}), {"S": "A"}, "problem_grid_rows"),
    (field("file"), "x", "problem_file"),
    (field("file"), {"file_id": 1, "token": 5}, "problem_file_token"),
    (field("text"), 5, "problem_text"),
    (field("text"), "x" * 5001, "problem_length"),
    (field("email"), "x", "problem_email"),
    (field("phone_number"), "x", "problem_phone"),
    (field("date"), "x", "problem_date"),
    (field("time"), "25:00", "problem_time"),
    (field("heading"), "x", "problem_display"),
]


@pytest.mark.parametrize("f,value,code", BAD, ids=[f"{f.type}-{c}" for f, _, c in BAD])
def test_every_answer_problem_is_said_in_both_languages(f, value, code):
    form = SimpleNamespace(fields=[f])
    with pytest.raises(AppError) as caught:
        answer_rules.validate_answer_values(form, {"9": value})
    err = caught.value
    assert err.code == "submissions.answer_invalid"
    assert err.params["problem"].code == f"submissions.{code}"
    english = i18n.t(err.code, "en", **err.params)
    arabic = i18n.t(err.code, "ar", **{**err.params, "question": "كم؟"})
    assert english == err.detail and english.startswith('Answer to "How many?" ')
    assert "{" not in english + arabic
    # nothing English left in it (formats aside)
    assert not any(c.isascii() and c.isalpha() for c in arabic.replace("YYYY-MM-DD", "").replace("HH:MM", ""))


def test_the_api_answers_in_the_callers_language(client, monkeypatch):
    form = make_form(type="questionnaire", max_attempts=None)
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda db, t: form)
    body = {"customer": DETAILS, "answers": {"101": "Z"}}
    res = client.post("/public/forms/tok/submit", json=body, headers={"Accept-Language": "ar"})
    assert res.status_code == 422 and res.json() == {
        "error": "submissions.answer_invalid", "detail": 'الإجابة على "Pick A" يجب أن تكون أحد الخيارات',
    }
    res = client.post("/public/forms/tok/submit", json={**body, "answers": {}}, headers={"Accept-Language": "ar"})
    assert res.json() == {"error": "submissions.field_required", "detail": "يرجى الإجابة على: Pick A"}
    # no field ids in what a respondent reads
    res = client.post("/public/forms/tok/submit", json={**body, "answers": {}})
    assert res.json()["detail"] == "Please answer: Pick A"


@pytest.mark.parametrize("f,value,ok", [
    (field("number", config={"min": 5}), 1, True),
    (field("number", config={"integer_only": True}), 1.5, True),
    (field("currency", config={"max": 5}), 99.999, True),
    (field("slider", config={"min": 0, "max": 10, "step": 2}), 3, True),
    (field("email"), "half@", True),
    (field("number"), "abc", False),
    (field("number"), float("inf"), False),
    (field("single_choice", options=["A", "B"]), "C", False),
    (field("text"), "x" * 5001, False),
])
def test_a_draft_takes_what_is_half_typed_but_not_what_it_never_could(f, value, ok):
    problem = answer_rules._problem(f, value, draft=True)
    assert (problem is None) is ok
    if ok:
        assert answer_rules._problem(f, value, draft=False) is not None


def test_a_closed_forms_dates_are_readable():
    form = make_form(settings={"opens_at": "2099-01-02T03:04:05Z"})
    with pytest.raises(AppError) as caught:
        behaviour.ensure_taking_responses(form, prefix="submissions")
    assert caught.value.detail == "This form opens on 2099-01-02 03:04 UTC"


# ── choices that hold commas ─────────────────────────────────────────────────

OPTIONS = ["Yes, always", "No", "Maybe, sometimes", "Yes"]


@pytest.mark.parametrize("text,parts", [
    ("No", ["No"]),
    ("Yes, always", ["Yes, always"]),
    ("Yes, always,No", ["Yes, always", "No"]),
    ("No,Maybe, sometimes,Yes", ["No", "Maybe, sometimes", "Yes"]),
    (" No , Yes ", ["No", "Yes"]),
    ("Yes,always", ["Yes", "always"]),  # not how the option is written
    ("", []),
    (",,", []),
    ("Gone, No", ["Gone", "No"]),
])
def test_a_list_of_choices_is_read_by_its_options(text, parts):
    assert split_choices(text, OPTIONS) == parts


def test_choices_with_commas_can_be_correct_answers_and_are_marked():
    key = FormFieldCreate(question="Q", type="multi_choice", options=OPTIONS, right_answer="Yes, always,Maybe, sometimes")
    assert key.right_answer == "Yes, always,Maybe, sometimes"
    with pytest.raises(ValueError):
        FormFieldCreate(question="Q", type="multi_choice", options=OPTIONS, right_answer="Yes, never")
    f = field("multi_choice", options=OPTIONS, right_answer=key.right_answer)
    assert service._correctness_fraction(f, ["Maybe, sometimes", "Yes, always"]) == 1.0
    assert service._correctness_fraction(f, ["Yes, always"]) == 0.0
    assert service._correctness_fraction(f, ["Yes, always", "Maybe, sometimes", "No"]) == 0.0
    # an answer written as text is read the same way
    assert service._correctness_fraction(f, "Maybe, sometimes,Yes, always") == 1.0


# ── drafts ───────────────────────────────────────────────────────────────────

@pytest.fixture
def mine(monkeypatch):
    form = make_form(type="questionnaire", max_attempts=None, settings={"edit_window_minutes": 45})
    sub = make_submission(form, answers={"101": "A", "102": "so far"})
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub)
    monkeypatch.setattr(subs_repo, "save", lambda db, s: s)
    return sub


def test_the_respondents_form_brings_back_what_they_saved(client, mine):
    body = client.get("/submissions/500/form", headers=employee_token(id=2)).json()
    assert body["answers"] == {"101": "A", "102": "so far"}
    assert body["edit_window_minutes"] == 45
    # theirs only
    assert client.get("/submissions/500/form", headers=employee_token(id=3)).status_code == 403
    assert client.get("/submissions/500/form", headers=employee_token(id=2, organisation_id=99)).status_code == 404


def test_a_cleared_answer_does_not_come_back(client, db, mine, monkeypatch):
    res = client.patch("/submissions/500/draft", headers=employee_token(id=2), json={"answers": {"102": None}})
    assert res.status_code == 200, res.text
    assert mine.answers == {"101": "A"}
    mine.answers = {"101": "A", "102": "so far"}
    monkeypatch.setattr(results_repo, "add_values", lambda db, rows: None)
    res = client.post("/submissions/500/submit", headers=employee_token(id=2), json={"answers": {"102": None}})
    assert res.status_code == 200, res.text
    assert mine.answers == {"101": "A"}


@pytest.mark.parametrize("method,path,body", [
    ("patch", "/submissions/500/draft", {"answers": {}}),
    ("post", "/submissions/500/submit", {"answers": {}}),
    ("post", "/submissions/500/edit", {"answers": {}}),
    ("put", "/submissions/500/grading", {"questions": {}, "override": None}),
])
def test_a_response_is_locked_before_it_is_read_to_change_it(client, mine, monkeypatch, method, path, body):
    order = []
    monkeypatch.setattr(subs_repo, "lock_submission", lambda db, sid: order.append(("lock", sid)))
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: order.append(("read", sid)) or mine)
    getattr(client, method)(path, headers=employee_token(id=2, permissions=["submissions:read"]), json=body)
    assert order[:2] == [("lock", 500), ("read", 500)]


def test_public_links_lock_their_response_too(client, monkeypatch):
    form = make_form(type="questionnaire", max_attempts=None, settings={"allow_resume": True, "edit_window_minutes": 30})
    draft = make_submission(form, id=600, user_id=None, started_at=NOW)
    sent = make_submission(form, id=601, user_id=None, status="submitted", submitted_at=NOW)
    order = []
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda db, t: form)
    monkeypatch.setattr(subs_repo, "lock_submission", lambda db, sid: order.append(sid))
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: {600: draft, 601: sent}.get(sid))
    resume, edit = behaviour.resume_token(draft), behaviour.edit_token(sent)
    client.put(f"/public/forms/tok/drafts/{resume}", json={"answers": {}})
    client.put(f"/public/forms/tok/responses/{edit}", json={"answers": {}})
    client.post("/public/forms/tok/submit", json={"customer": DETAILS, "answers": {}, "resume_token": resume})
    assert order == [600, 601, 600]
    # only looking locks nothing
    client.get(f"/public/forms/tok/drafts/{resume}")
    client.get(f"/public/forms/tok/responses/{edit}")
    assert order == [600, 601, 600]


def test_a_limited_form_counts_one_respondents_tries_in_turn(client, monkeypatch):
    form = make_form(type="questionnaire", max_attempts=None, settings={"one_response_per_person": True})
    customer = Customer(id=5, organisation_id=10, email="ann@acme.io", first_name="Ann", last_name="Lee")
    order = []
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda db, t: form)
    monkeypatch.setattr(customers_repo, "get_by_email", lambda db, **kw: customer)
    monkeypatch.setattr(subs_repo, "lock_respondent", lambda db, fid, who: order.append(("lock", fid, who)))
    monkeypatch.setattr(subs_repo, "count_finalized_attempts", lambda db, **kw: order.append("count") or 1)
    res = client.post("/public/forms/tok/submit", json={"customer": DETAILS, "answers": {"101": "A"}})
    assert res.status_code == 409 and res.json()["error"] == "public_forms.already_responded"
    assert order == [("lock", 7, "customer:5"), "count"]


# ── a saved draft's link ─────────────────────────────────────────────────────

def test_a_draft_is_not_carried_on_outside_the_forms_dates(client, monkeypatch):
    form = make_form(type="questionnaire", max_attempts=None, settings={"allow_resume": True, "closes_at": "2020-01-01T00:00:00Z"})
    draft = make_submission(form, id=600, user_id=None, started_at=NOW)
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda db, t: form)
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: draft)
    res = client.get(f"/public/forms/tok/drafts/{behaviour.resume_token(draft)}")
    assert res.status_code == 409 and res.json()["error"] == "public_forms.closed_on"


def test_a_draft_says_who_and_where_it_is_about(client, monkeypatch):
    from modules.employees import repository as employees_repo
    from modules.units import repository as units_repo

    form = make_form(type="questionnaire", max_attempts=None, settings={"allow_resume": True, "subject": {"unit": "required"}})
    draft = make_submission(form, id=600, user_id=None, started_at=NOW, subject_employee_id=3, subject_unit_id=4, subject_source="link")
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda db, t: form)
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: draft)
    monkeypatch.setattr(employees_repo, "get_employee", lambda db, i: SimpleNamespace(first_name="Sara", last_name="Ali"))
    monkeypatch.setattr(units_repo, "get_unit", lambda db, i: SimpleNamespace(name="North"))
    served = client.get(f"/public/forms/tok/drafts/{behaviour.resume_token(draft)}").json()["form"]
    assert served["subject"] == {"employee_name": "Sara Ali", "unit_name": "North"}
    assert served["subject_missing"] is False


@pytest.mark.parametrize("limit,used,can", [(None, 3, True), (1, 1, False), (2, 1, True)])
def test_a_personal_link_says_whether_it_can_be_answered_again(client, monkeypatch, limit, used, can):
    form = make_form(type="questionnaire", max_attempts=limit)
    customer = Customer(id=5, organisation_id=10, email="ann@acme.io", first_name="Ann", last_name="Lee")
    assignment = SimpleNamespace(
        id=300, form_id=7, customer_id=5, organisation_id=10, opened_at=NOW, answered_at=NOW, submission_id=1,
    )
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda db, t: form)
    monkeypatch.setattr(assignments_repo, "get", lambda db, i: assignment)
    monkeypatch.setattr(assignments_repo, "find", lambda db, **kw: assignment)
    monkeypatch.setattr(customers_repo, "get", lambda db, i: customer)
    monkeypatch.setattr(subs_repo, "count_finalized_attempts", lambda db, **kw: used)
    token = behaviour.invite_token(7, 5, 300)
    body = client.get(f"/public/forms/tok?invite={token}").json()
    assert body["invite"] == {"first_name": "Ann", "answered": True, "can_answer": can}


# ── exams ────────────────────────────────────────────────────────────────────

def test_an_expired_exam_attempt_counts_and_a_questionnaires_draft_does_not():
    assert service.used_statuses(make_form(type="exam")) == ("submitted", "late", "expired")
    assert service.used_statuses(make_form(type="questionnaire")) == ("submitted", "late")


def test_letting_the_time_run_out_buys_no_other_attempt(client, monkeypatch):
    form = make_form(type="exam", max_attempts=1)
    asked = {}

    def count(db, **kw):
        asked.update(kw)
        return 1 if "expired" in kw["statuses"] else 0

    monkeypatch.setattr(forms_repo, "get_form", lambda db, i: form)
    monkeypatch.setattr(subs_repo, "find_open_submission", lambda db, **kw: None)
    monkeypatch.setattr(subs_repo, "count_finalized_attempts", count)
    monkeypatch.setattr(subs_repo, "create_submission", lambda *a, **k: pytest.fail("no attempt left"))
    res = client.post("/submissions/start", headers=employee_token(id=2), json={"form_id": 7})
    assert res.status_code == 409 and res.json()["error"] == "submissions.attempts_used"
    assert asked["user_id"] == 2


# ── the order people meet questions in ───────────────────────────────────────

def test_questions_come_section_by_section():
    form = make_form(type="questionnaire")
    # a field's order counts within its section, and section 2 comes first here
    form.sections = [{"id": 1, "title": "B", "order": 1}, {"id": 2, "title": "A", "order": 0}]
    form.fields = [
        field("text", id=1, section_id=1, order=0), field("text", id=2, section_id=2, order=1),
        field("text", id=3, section_id=1, order=1), field("text", id=4, section_id=2, order=0),
    ]
    assert [f.id for f in logic.ordered_fields(form)] == [4, 2, 1, 3]


def test_a_response_lists_its_questions_and_sections_in_that_order(client, monkeypatch):
    form = make_form(type="questionnaire", scoring={"enabled": True})
    form.fields[1].order = 0  # both are first in their own section
    form.fields[0].order = 0
    form.fields.reverse()
    republish(form)
    sub = make_submission(form, status="submitted", submitted_at=NOW, answers={"101": "A"}, score=50.0,
                          scores={"scored": True, "total": 50.0, "sections": [{"id": 2, "score": 1, "weight": 1}]},
                          subject_unit_id=1)
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub)
    # a reviewer of unit 1, where it counts (M5)
    reviewer = employee_token(id=9, permissions=["submissions:read"], unit_id=1, assigned_unit_ids=[1])
    body = client.get("/submissions/500/detail", headers=reviewer).json()
    assert [f["id"] for f in body["fields"]] == [101, 102]
    assert body["sections"] == [{"id": 1, "title": "Basics"}, {"id": 2, "title": "More"}]
    # the owner, before results are revealed, gets neither
    hidden = client.get("/submissions/500/detail", headers=employee_token(id=2)).json()
    assert hidden["sections"] == [] and hidden["scores"] is None


# ── what an employee is offered ──────────────────────────────────────────────

@pytest.mark.parametrize("settings,type_,rows,expected", [
    ({}, "questionnaire", [], {"can_start": True, "availability": "open", "attempts_used": 0}),
    ({}, "questionnaire", ["submitted"], {"can_start": True, "attempts_used": 1, "my_status": "submitted"}),
    ({"one_response_per_person": True}, "questionnaire", ["submitted"], {"can_start": False, "max_attempts": 1}),
    ({"max_attempts": 2}, "exam", ["submitted"], {"can_start": True, "attempts_used": 1}),
    ({"max_attempts": 2}, "exam", ["submitted", "expired"], {"can_start": False, "attempts_used": 2}),
    ({"max_attempts": 1}, "exam", ["in_progress"], {"can_start": True, "my_status": "in_progress"}),
    ({"opens_at": "2099-01-01T00:00:00Z"}, "questionnaire", [], {"can_start": False, "availability": "not_yet_open"}),
    ({"closes_at": "2020-01-01T00:00:00Z"}, "questionnaire", ["in_progress"], {"can_start": False, "availability": "closed"}),
])
def test_my_forms_say_what_can_be_started(client, db, monkeypatch, settings, type_, rows, expected):
    form = make_form(type=type_, time_limit_minutes=None, max_attempts=settings.get("max_attempts"), settings=settings)
    found = [
        SimpleNamespace(form_id=7, status=s, expires_at=None, submitted_at=NOW - timedelta(hours=i))
        for i, s in enumerate(rows)
    ]
    monkeypatch.setattr(forms_repo, "list_forms_assigned", lambda db, **kw: [form])
    monkeypatch.setattr(forms_repo, "count_forms_assigned", lambda db, **kw: 1)
    monkeypatch.setattr(db, "execute", lambda *a, **k: SimpleNamespace(all=lambda: found), raising=False)
    res = client.get("/forms/assigned-to-me", headers=employee_token(id=2))
    assert res.status_code == 200, res.text
    (item,) = res.json()["items"]
    assert {k: item[k] for k in expected} == expected


def test_an_exam_that_ran_out_of_time_unmarked_uses_its_attempt(client, db, monkeypatch):
    form = make_form(type="exam", max_attempts=1)
    row = SimpleNamespace(form_id=7, status="in_progress", expires_at=NOW - timedelta(hours=1), submitted_at=None)
    monkeypatch.setattr(forms_repo, "list_forms_assigned", lambda db, **kw: [form])
    monkeypatch.setattr(forms_repo, "count_forms_assigned", lambda db, **kw: 1)
    monkeypatch.setattr(db, "execute", lambda *a, **k: SimpleNamespace(all=lambda: [row]), raising=False)
    (item,) = client.get("/forms/assigned-to-me", headers=employee_token(id=2)).json()["items"]
    assert item["my_status"] == "expired" and item["can_start"] is False and item["attempts_used"] == 1
