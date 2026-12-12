"""E2.11 batch D: attempt policy (T2.11.15), bulk grading (T2.11.16), answer
feedback (T2.11.17) and WhatsApp/SMS invitations (T2.11.18)."""

from datetime import datetime, timezone

import pytest
from sqlalchemy.dialects import postgresql

from modules.audit.model import AuditEvent
from modules.customer_assignments import repository as assignments_repo
from modules.customer_assignments.model import FormCustomerAssignment
from modules.customers import repository as customers_repo
from modules.customers.model import Customer
from modules.forms import repository as forms_repo
from modules.forms.dto import FormFieldCreate, FormSettings, read_feedback
from modules.forms.model import FormField
from modules.notifications import service as notifications
from modules.notifications.model import NotificationDelivery
from modules.organisations.model import Organisation
from modules.results import repository as results_repo
from modules.results import service as results_service
from modules.submissions import repository as subs_repo
from modules.submissions import service as subs_service
from tests.conftest import employee_token, make_form, make_submission, republish

# reviews unit 1, where the responses below count (M5)
REVIEWER = employee_token(id=9, permissions=["submissions:read"], unit_id=1, assigned_unit_ids=[1])
RESPONDENT = employee_token(id=2)
ADMIN = employee_token(id=1, organisation_id=10, is_admin=True, permissions=["customers:read"])


def sql(c) -> str:
    return str(c.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


# ── T2.11.15 attempt policy ─────────────────────────────────────────────────

def test_the_policy_is_a_form_setting_defaulting_to_every_attempt():
    assert FormSettings().attempt_policy == "all"
    assert FormSettings(attempt_policy="best").attempt_policy == "best"
    with pytest.raises(ValueError):
        FormSettings(attempt_policy="worst")


@pytest.mark.parametrize("policy, order", [("best", "score DESC NULLS LAST"), ("latest", "coalesce(submissions.submitted_at")])
def test_best_and_latest_keep_one_finished_attempt_per_person(policy, order):
    text = sql(results_repo.counting_attempt(policy))
    assert "row_number() OVER (PARTITION BY submissions.form_id" in text and order in text
    # unfinished attempts and people nobody can name pass through
    assert "NOT IN ('submitted', 'late')" in text and "IS NULL" in text


def test_every_attempt_and_average_add_no_condition():
    for policy in ("all", "average"):
        assert results_repo.submission_conditions(attempt_policy=policy) == []
    assert len(results_repo.submission_conditions(attempt_policy="best")) == 1


def test_results_pass_the_forms_policy_on(client, monkeypatch):
    form = make_form(published=False, type="exam", settings={"attempt_policy": "latest"})
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form if fid == 7 else None)
    seen = {}

    def aggregate(db, **kw):
        seen.update(kw)
        return [], False

    def overview(db, **kw):
        seen["average_attempts"] = kw["average_attempts"]
        seen["overview_conditions"] = kw["conditions"]
        return {}

    monkeypatch.setattr(results_repo, "aggregate", aggregate)
    monkeypatch.setattr(results_repo, "overview", overview)
    monkeypatch.setattr(forms_repo, "list_versions", lambda db, fid: [])
    monkeypatch.setattr(results_repo, "grid_counts", lambda db, **kw: [])
    monkeypatch.setattr(results_repo, "latest_texts", lambda db, **kw: {})
    monkeypatch.setattr(results_repo, "json_answers", lambda db, **kw: {})
    assert client.post("/results/summary", headers=employee_token(id=9, is_admin=True), json={"form_id": 7}).status_code == 200
    assert seen["attempt_policy"] == "latest"
    client.post("/results/overview", headers=employee_token(id=9, is_admin=True), json={"form_id": 7})
    assert seen["average_attempts"] is False and len(seen["overview_conditions"]) == 1
    form.settings = {"attempt_policy": "average"}
    client.post("/results/overview", headers=employee_token(id=9, is_admin=True), json={"form_id": 7})
    assert seen["average_attempts"] is True and seen["overview_conditions"] == []


def test_another_organisations_results_are_not_found(client, monkeypatch):
    form = make_form(published=False)
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form)
    other = employee_token(id=80, organisation_id=20, is_admin=True)
    assert client.post("/results/overview", headers=other, json={"form_id": 7}).status_code == 404


# ── T2.11.16 bulk grading ───────────────────────────────────────────────────

def q(id, type, weight=1.0, **attrs) -> FormField:
    return FormField(
        id=id, key=f"k{id}", question=f"Q{id}", type=type, options=attrs.pop("options", None),
        right_answer=attrs.pop("right_answer", None), order=id, help_text=None, is_required=False,
        score_weight=weight, section_id=None, branching=None, **attrs,
    )


def essay_exam():
    form = make_form(published=False, sections=None)
    form.fields = [form.fields[0], q(103, "long_text", 3.0), q(104, "long_text", 2.0)]
    form.fields[0].section_id = None
    republish(form)
    return form


@pytest.fixture
def pile(monkeypatch):
    """Submissions 500 and 501 of org 10's exam, 600 of org 99's."""
    form = essay_exam()
    foreign = essay_exam()
    foreign.organisation_id = 99
    subs = {}
    for sid, f, status in ((500, form, "submitted"), (501, form, "submitted"), (502, form, "in_progress"), (600, foreign, "submitted")):
        answers = {"101": "A", "103": "essay", "104": "more"}
        s = make_submission(f, id=sid, status=status, answers=answers, submitted_at=datetime(2026, 1, 2, tzinfo=timezone.utc))
        result = subs_service.grade(f, answers)
        s.score, s.scores = result.total, result.as_json(f)
        subs[sid] = s
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: subs.get(sid))
    monkeypatch.setattr(subs_repo, "save", lambda db, s: s)
    monkeypatch.setattr(results_repo, "delete_values", lambda db, sid: None)
    monkeypatch.setattr(results_repo, "add_values", lambda db, rows: None)
    monkeypatch.setattr(results_repo, "unit_of_values", lambda db, sid: 1)
    return subs


URL = "/submissions/grading/bulk"


def audits(db, action):
    return [o for o in db.added if isinstance(o, AuditEvent) and o.action == action]


def test_several_answers_are_graded_at_once_and_audited_each(client, db, pile):
    res = client.post(URL, headers=REVIEWER, json={"items": [
        {"submission_id": 500, "questions": {"103": {"points": 3, "comment": "Great"}}},
        {"submission_id": 501, "questions": {"103": {"points": 1}, "104": {"points": 2}}},
    ]})
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["graded"], body["failed"]) == (2, 0)
    assert pile[500].grading["questions"]["103"]["comment"] == "Great"
    assert pile[501].grading["questions"]["104"]["points"] == 2
    assert len(audits(db, "submission.graded")) == 2


def test_marks_already_given_to_other_questions_are_kept(client, pile):
    client.post(URL, headers=REVIEWER, json={"items": [{"submission_id": 500, "questions": {"103": {"points": 2}}}]})
    client.post(URL, headers=REVIEWER, json={"items": [{"submission_id": 500, "questions": {"104": {"points": 1}}}]})
    assert set(pile[500].grading["questions"]) == {"103", "104"}


def test_another_organisations_submission_refuses_the_whole_request(client, db, pile):
    res = client.post(URL, headers=REVIEWER, json={"items": [
        {"submission_id": 500, "questions": {"103": {"points": 3}}},
        {"submission_id": 600, "questions": {"103": {"points": 3}}},
    ]})
    assert res.status_code == 404
    # nothing was graded, not even the one of this organisation
    assert pile[500].grading is None and audits(db, "submission.graded") == []


def test_unfinished_or_own_or_too_generous_marks_are_reported_per_item(client, pile):
    pile[501].user_id = 9  # the reviewer's own response
    res = client.post(URL, headers=REVIEWER, json={"items": [
        {"submission_id": 500, "questions": {"103": {"points": 9}}},
        {"submission_id": 501, "questions": {"103": {"points": 1}}},
        {"submission_id": 502, "questions": {"103": {"points": 1}}},
    ]})
    assert res.status_code == 200
    errors = [r["error"] for r in res.json()["results"]]
    assert errors == ["submissions.grade_points_too_high", "submissions.grade_own", "submissions.not_finalized"]
    assert res.json()["failed"] == 3 and all(r["message"] for r in res.json()["results"])


def test_only_the_forms_reviewers_may_bulk_grade(client, pile):
    res = client.post(URL, headers=employee_token(id=3), json={"items": [{"submission_id": 500, "questions": {"103": {"points": 1}}}]})
    assert res.json()["results"][0]["error"] == "submissions.grade_denied"


def test_the_request_is_bounded_and_duplicates_refused(client, pile):
    item = {"submission_id": 500, "questions": {"103": {"points": 1}}}
    assert client.post(URL, headers=REVIEWER, json={"items": [item, item]}).status_code == 422
    assert client.post(URL, headers=REVIEWER, json={"items": []}).status_code == 422
    many = [{"submission_id": i, "questions": {"103": {"points": 1}}} for i in range(101)]
    assert client.post(URL, headers=REVIEWER, json={"items": many}).status_code == 422


# ── T2.11.17 answer feedback ────────────────────────────────────────────────

def choice(**kw):
    data = dict(question="Pick", type="single_choice", options=["A", "B"], right_answer="A")
    return FormFieldCreate(**{**data, **kw})


def test_feedback_is_kept_in_the_answer_key():
    f = choice(scoring={"feedback": {"A": "Right: because...", "B": " No "}})
    assert f.scoring == {"feedback": {"A": "Right: because...", "B": "No"}}
    assert read_feedback("single_choice", f.scoring)["B"] == "No"
    assert read_feedback("text", f.scoring) == {}


def test_feedback_of_a_removed_option_is_dropped_and_blank_feedback_refused():
    assert choice(scoring={"feedback": {"A": "x", "Z": "?"}}).scoring == {"feedback": {"A": "x"}}
    assert choice(scoring={"feedback": {"Z": "?"}}).scoring is None
    with pytest.raises(ValueError):
        choice(scoring={"feedback": {"A": ""}})


@pytest.fixture
def explained(monkeypatch):
    form = make_form(published=False, results_revealed=False)
    form.fields[0].scoring = {"feedback": {"A": "Because A", "B": "Not B"}}
    republish(form)
    sub = make_submission(form, status="submitted", answers={"101": "B"}, submitted_at=datetime(2026, 1, 2, tzinfo=timezone.utc))
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub if sid == 500 else None)
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form)
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda db, t: form if t == "tok" else None)
    monkeypatch.setattr(forms_repo, "form_has_submissions", lambda db, fid: False)
    return form, sub


def test_feedback_is_shown_only_once_results_are_revealed(client, explained):
    form, sub = explained
    hidden = client.get("/submissions/500/detail", headers=RESPONDENT).json()
    assert "Because A" not in str(hidden) and all(f.get("feedback") is None for f in hidden["fields"])
    sub.results_revealed = True
    shown = client.get("/submissions/500/detail", headers=RESPONDENT).json()
    assert shown["fields"][0]["feedback"] == {"A": "Because A", "B": "Not B"}


def test_the_form_a_respondent_receives_has_no_feedback(client, explained):
    form, _ = explained
    for res in (client.get("/public/forms/tok"), client.get("/forms/7", headers=employee_token(id=9, permissions=["forms:read"]))):
        assert "Because A" not in res.text


# ── T2.11.18 WhatsApp and SMS invitations ───────────────────────────────────

@pytest.fixture
def invites(monkeypatch):
    form = make_form(type="questionnaire", name="Visit", max_attempts=None, time_limit_minutes=None)
    form.organisations = Organisation(id=10, name="Acme")
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form if fid == 7 else None)
    phones = {1: "+968 9123-4567", 2: None, 3: "0501234567"}
    found = {}
    for i, phone in phones.items():
        a = FormCustomerAssignment(
            id=300 + i, organisation_id=10, form_id=7, customer_id=i,
            assigned_at=datetime(2026, 11, 1, tzinfo=timezone.utc), email_count=0,
        )
        a.customer = Customer(id=i, organisation_id=10, first_name=f"C{i}", last_name="X", email=f"c{i}@a.io", phone=phone)
        a.form = form
        found[a.id] = a
    monkeypatch.setattr(assignments_repo, "lock_to_invite", lambda db, *, organisation_id, form_id, emailed_before, limit: [
        a for a in found.values() if a.organisation_id == organisation_id and a.form_id == form_id][:limit])
    monkeypatch.setattr(assignments_repo, "lock_by_ids", lambda db, *, organisation_id, form_id, assignment_ids: [
        a for a in found.values() if a.id in assignment_ids and a.organisation_id == organisation_id])
    return found


INVITE = "/forms/7/customer-assignments/invitations"


def deliveries(db):
    return [o for o in db.added if isinstance(o, NotificationDelivery)]


def test_whatsapp_goes_to_the_phone_in_international_form(client, db, invites, monkeypatch):
    monkeypatch.setenv("WHATSAPP_PROVIDERS", "log")
    res = client.post(INVITE, headers=ADMIN, json={"channel": "whatsapp"})
    assert res.status_code == 202, res.text
    # one has no number, one a national one that can't be sent to
    assert res.json()["queued"] == 1 and res.json()["no_phone"] == 2
    [d] = deliveries(db)
    assert d.channel == "whatsapp" and d.address == "+96891234567" and d.organisation_id == 10
    assert d.template == "form.invitation" and "invite=" in d.link
    assert invites[301].email_status == "queued" and invites[302].email_status is None
    [event] = [o for o in db.added if isinstance(o, AuditEvent) and o.action == "form.invitations_sent"]
    assert event.data == {"customers": 1, "channel": "whatsapp"} and "9123" not in str(event.data)
    # a short text with the link, no HTML
    message = notifications.message_for(d)
    assert "/public/form/tok?invite=" in message.text and message.html is None


def test_a_channel_with_no_provider_is_off(client, db, invites, monkeypatch):
    monkeypatch.delenv("SMS_PROVIDERS", raising=False)
    res = client.post(INVITE, headers=ADMIN, json={"channel": "sms"})
    assert res.status_code == 409 and res.json()["error"] == "customer_assignments.channel_off"
    assert deliveries(db) == []


def test_sms_follows_the_same_once_a_day_rule(client, db, invites, monkeypatch):
    monkeypatch.setenv("SMS_PROVIDERS", "log")
    first = client.post(INVITE, headers=ADMIN, json={"channel": "sms", "assignment_ids": [301]}).json()
    again = client.post(INVITE, headers=ADMIN, json={"channel": "sms", "assignment_ids": [301]}).json()
    assert first["queued"] == 1 and again["queued"] == 0 and again["recently_emailed"] == 1


def test_another_organisations_assignments_are_not_found(client, db, invites, monkeypatch):
    monkeypatch.setenv("SMS_PROVIDERS", "log")
    other = employee_token(id=80, organisation_id=20, is_admin=True, permissions=["customers:read"])
    assert client.post(INVITE, headers=other, json={"channel": "sms"}).status_code == 404
    assert deliveries(db) == []


def test_unknown_channels_are_refused(client, invites):
    assert client.post(INVITE, headers=ADMIN, json={"channel": "telegram"}).status_code == 422


def test_unknown_assignments_are_not_found_even_with_the_channel_off(client, db, invites, monkeypatch):
    # not found comes first: a channel being off mustn't answer for ids that aren't ours
    monkeypatch.delenv("SMS_PROVIDERS", raising=False)
    monkeypatch.delenv("EMAIL_PROVIDERS", raising=False)
    for channel in ("sms", "email"):
        res = client.post(INVITE, headers=ADMIN, json={"channel": channel, "assignment_ids": [999]})
        assert res.status_code == 404 and res.json()["error"] == "customer_assignments.not_found"
    assert deliveries(db) == []
