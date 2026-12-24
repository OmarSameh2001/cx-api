"""E2.10, T2.10.13: the review of a finished response. In review, approved
or rejected (with a reason), reopened; who reviews it and by when. The form's
reviewers only; audited; submission.status_changed in the same transaction;
the assignee is told in the app; the list filters by it."""

from datetime import datetime, timedelta, timezone

import pytest

from modules.audit.model import AuditEvent
from modules.employees import repository as employees_repo
from modules.employees.model import Employee
from modules.events.model import OutboxEvent
from modules.notifications import service as notifications
from modules.submissions import repository as subs_repo
from modules.submissions.repository import review_conditions
from modules.units import repository as units_repo
from tests.conftest import employee_token, make_form, make_submission

# reviews unit 1, the unit the response counts under (M5)
REVIEWER = employee_token(id=1, permissions=["submissions:read", "submissions:update"], unit_id=1, assigned_unit_ids=[1])
ADMIN = employee_token(id=1, is_admin=True)
OUTSIDER = employee_token(id=3, permissions=["forms:read"])
OTHER_ORG = employee_token(id=1, organisation_id=99, is_admin=True)


@pytest.fixture
def response(monkeypatch):
    form = make_form(published=True, created_by=9)
    sub = make_submission(form, status="submitted", submitted_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
                          subject_unit_id=1)
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub if sid == sub.id else None)
    monkeypatch.setattr(subs_repo, "lock_submission", lambda db, sid: None)
    monkeypatch.setattr(subs_repo, "save", lambda db, s: s)
    people = {
        5: Employee(id=5, first_name="Rana", last_name="Review", organisation_id=form.organisation_id, is_active=True,
                    role_id=3, unit_id=1),
        # reviews another unit's responses
        12: Employee(id=12, first_name="Nour", last_name="North", organisation_id=form.organisation_id, is_active=True,
                     role_id=3, unit_id=2),
        # over the unit the response counts under
        10: Employee(id=10, first_name="Omar", last_name="Over", organisation_id=form.organisation_id, is_active=True,
                     role_id=3, unit_id=4),
        # no unit at all, but an admin
        11: Employee(id=11, first_name="Adel", last_name="Admin", organisation_id=form.organisation_id, is_active=True,
                     role_id=5),
        # active, of the organisation, but can't review responses
        8: Employee(id=8, first_name="Sam", last_name="Staff", organisation_id=form.organisation_id, is_active=True,
                    role_id=4, unit_id=1),
        6: Employee(id=6, first_name="Gone", last_name="Away", organisation_id=form.organisation_id, is_active=False),
        7: Employee(id=7, first_name="Else", last_name="Where", organisation_id=99, is_active=True),
    }
    monkeypatch.setattr(employees_repo, "get_employee", lambda db, eid: people.get(eid))
    from modules.auth import repository as auth_repo

    roles = {3: ("Reviewer", False, ["submissions:read"]), 4: ("Staff", False, ["forms:read"]), 5: ("Admin", True, [])}
    monkeypatch.setattr(auth_repo, "get_role_claims", lambda db, rid: roles.get(rid))
    monkeypatch.setattr(units_repo, "get_descendant_unit_ids", lambda db, uid: {4: [4, 1]}.get(uid, [uid]))
    told = []
    monkeypatch.setattr(notifications, "notify", lambda db, **kw: told.append(kw) or ([], []))
    sub.review_assignee = None
    return sub, told


def review(client, body, headers=REVIEWER):
    return client.put("/submissions/500/review", headers=headers, json=body)


def test_a_review_goes_in_review_then_approved(client, db, response):
    sub, told = response
    due = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0)
    res = review(client, {"status": "in_review", "assignee_id": 5, "due_at": due.isoformat()})
    assert res.status_code == 200, res.text
    body = res.json()["review"]
    assert body["status"] == "in_review" and body["assignee_id"] == 5 and body["overdue"] is False
    assert sub.review_status == "in_review" and sub.review_assignee_id == 5
    # the assignee hears about it, with a link to the response
    assert told[0]["recipient_ids"] == [5] and told[0]["template"] == "submission.review_assigned"
    assert told[0]["link"] == "/submissions/500"
    events = [o for o in db.added if isinstance(o, OutboxEvent)]
    assert [e.event_type for e in events] == ["submission.status_changed"]
    audit = [o for o in db.added if isinstance(o, AuditEvent)]
    assert audit[0].action == "submission.review_changed"

    res = review(client, {"status": "approved"})
    assert res.status_code == 200, res.text
    assert sub.review_status == "approved" and sub.reviewed_by == 1 and sub.reviewed_at is not None


def test_a_rejection_needs_a_reason_and_can_be_reopened(client, response):
    sub, _ = response
    assert review(client, {"status": "in_review"}).status_code == 200
    res = review(client, {"status": "rejected"})
    assert res.status_code == 422 and res.json()["error"] == "submissions.review_reason_required"
    assert review(client, {"status": "rejected", "reason": "The photo is missing"}).status_code == 200
    assert sub.review_reason == "The photo is missing"
    res = review(client, {"status": "in_review", "reason": "Photo added"})
    assert res.status_code == 200 and sub.review_status == "in_review" and sub.review_reason == "Photo added"


def test_a_review_only_moves_forward_or_reopens(client, response):
    # nothing reviewed yet can't be approved straight away
    res = review(client, {"status": "approved"})
    assert res.status_code == 409 and res.json()["error"] == "submissions.review_move"


def test_assigning_someone_starts_the_review(client, response):
    sub, _ = response
    assert review(client, {"assignee_id": 5}).status_code == 200
    assert sub.review_status == "in_review"
    # taken off again, still in review
    assert review(client, {"assignee_id": None}).status_code == 200
    assert sub.review_assignee_id is None and sub.review_status == "in_review"


def test_someone_who_already_has_it_keeps_it_though_of_another_unit(client, response):
    """The panel sends the assignee along with a new date."""
    sub, _ = response
    sub.review_status, sub.review_assignee_id = "in_review", 12
    due = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0)
    assert review(client, {"assignee_id": 12, "due_at": due.isoformat()}).status_code == 200
    assert sub.review_due_at == due and sub.review_assignee_id == 12
    # but not once they have left
    sub.review_assignee_id = 6
    assert review(client, {"assignee_id": 6, "due_at": None}).status_code == 422


@pytest.mark.parametrize("assignee", [6, 7, 8, 404])
def test_the_assignee_is_an_active_reviewer_of_the_organisation(client, response, assignee):
    res = review(client, {"assignee_id": assignee})
    assert res.status_code == 422 and res.json()["error"] == "submissions.review_assignee_invalid"


def test_the_assignee_can_open_the_response(client, response):
    """The rule of in_reviewer_units: someone of another unit would get a 404
    on the link they are sent."""
    sub, told = response
    res = review(client, {"assignee_id": 12})
    assert res.status_code == 422 and res.json()["error"] == "submissions.review_assignee_invalid"
    assert "unit" in res.json()["detail"]
    assert "الوحدة" in review(client, {"assignee_id": 12}, {**REVIEWER, "Accept-Language": "ar"}).json()["detail"]
    assert sub.review_status is None and told == []
    for assignee in (5, 10, 11):
        assert review(client, {"assignee_id": assignee}).status_code == 200, assignee
    # the form's creator, whatever their unit and role
    sub.form.created_by = 8
    assert review(client, {"assignee_id": 8}).status_code == 200


def test_only_the_forms_reviewers_review(client, response):
    assert review(client, {"status": "in_review"}, headers=OUTSIDER).status_code == 403
    # another organisation's response doesn't exist for them
    assert review(client, {"status": "in_review"}, headers=OTHER_ORG).status_code == 404
    assert review(client, {"status": "in_review"}, headers=ADMIN).status_code == 200


def test_an_unfinished_response_isnt_reviewed(client, response):
    sub, _ = response
    sub.status = "in_progress"
    assert review(client, {"status": "in_review"}).status_code == 409


def test_overdue_is_worked_out(client, response):
    sub, _ = response
    sub.review_status = "in_review"
    sub.review_due_at = datetime.now(timezone.utc) - timedelta(hours=1)
    res = client.get("/submissions/500", headers=REVIEWER)
    assert res.json()["review"]["overdue"] is True


def test_respondents_dont_see_the_review(client, response):
    sub, _ = response
    sub.review_status = "rejected"
    sub.review_reason = "internal"
    res = client.get("/submissions/500", headers=employee_token(id=2))
    assert res.status_code == 200 and res.json()["review"] is None


def test_the_list_filters_by_review():
    now = datetime(2026, 12, 9, tzinfo=timezone.utc)
    assert review_conditions([], now) == []
    text = str(review_conditions(["none", "approved", "overdue"], now)[0].compile(compile_kwargs={"literal_binds": False}))
    assert "review_status IS NULL" in text and "review_status IN" in text and "review_due_at <" in text


def test_a_responses_history_is_for_the_forms_reviewers(db, response):
    from common.errors import AppError
    from modules.audit import access
    from modules.auth.dto import EmployeePrincipal

    def principal(**kw):
        base = dict(id=1, organisation_id=10, permissions=[], is_admin=False, is_platform_admin=False,
                    assigned_unit_ids=[], unit_id=None, jti="t")
        return EmployeePrincipal(**{**base, **kw})

    assert access.check(db, principal(permissions=["submissions:read"], unit_id=1, assigned_unit_ids=[1]),
                        "submission", 500).organisation_id == 10
    # a reviewer of another unit: missing (M5)
    with pytest.raises(AppError) as e:
        access.check(db, principal(permissions=["submissions:read"], unit_id=2, assigned_unit_ids=[2]), "submission", 500)
    assert e.value.status_code == 404
    with pytest.raises(AppError) as e:
        access.check(db, principal(id=3, permissions=["forms:read"]), "submission", 500)
    assert e.value.status_code == 403
    with pytest.raises(AppError) as e:
        access.check(db, principal(organisation_id=99, is_admin=True), "submission", 500)
    assert e.value.status_code == 404


# ── an anonymous respondent's changes don't name them (review blocker) ──────

def test_an_anonymous_responses_edit_is_logged_without_who_made_it(client, db, monkeypatch, response):
    from modules.results import repository as results_repo

    sub, _ = response
    sub.form.settings = {"anonymous": True, "edit_window_minutes": 30}
    sub.form.type = "questionnaire"
    sub.user_id = 2
    sub.submitted_at = datetime.now(timezone.utc)
    monkeypatch.setattr(results_repo, "delete_values", lambda db, sid: None)
    monkeypatch.setattr(results_repo, "unit_of_values", lambda db, sid: None)
    res = client.post("/submissions/500/edit", headers=employee_token(id=2), json={"answers": {"101": "B"}})
    assert res.status_code == 200, res.text
    (entry,) = [o for o in db.added if isinstance(o, AuditEvent) and o.action == "submission.edited"]
    assert entry.actor_id is None and entry.ip is None


def test_a_named_responses_edit_still_says_who(client, db, monkeypatch, response):
    from modules.results import repository as results_repo

    sub, _ = response
    sub.form.settings = {"edit_window_minutes": 30}
    sub.form.type = "questionnaire"
    sub.user_id = 2
    sub.submitted_at = datetime.now(timezone.utc)
    monkeypatch.setattr(results_repo, "delete_values", lambda db, sid: None)
    monkeypatch.setattr(results_repo, "unit_of_values", lambda db, sid: None)
    assert client.post("/submissions/500/edit", headers=employee_token(id=2),
                       json={"answers": {"101": "B"}}).status_code == 200
    (entry,) = [o for o in db.added if isinstance(o, AuditEvent) and o.action == "submission.edited"]
    assert entry.actor_id == 2


def test_an_anonymous_responses_history_hides_its_respondent(client, monkeypatch, response):
    """Entries logged before edits stopped naming anyone are hidden when read."""
    from modules.audit import repository as audit_repo

    sub, _ = response
    sub.form.type = "questionnaire"
    sub.form.settings = {"anonymous": True}
    at = datetime(2026, 12, 2, tzinfo=timezone.utc)
    rows = [
        AuditEvent(id=1, occurred_at=at, organisation_id=10, severity=2, action="submission.edited",
                   entity_type="submission", entity_id=500, actor_id=2, ip="10.0.0.2", correlation_id=None),
        AuditEvent(id=2, occurred_at=at, organisation_id=10, severity=2, action="submission.review_changed",
                   entity_type="submission", entity_id=500, actor_id=1, ip="10.0.0.1", correlation_id=None),
    ]
    monkeypatch.setattr(audit_repo, "list_events", lambda db, **kw: (rows, None))
    asked = {}

    def names(db, *, organisation_id, wanted):
        asked.update(wanted)
        return {"employee": {i: f"person {i}" for i in wanted["employee"]}}

    monkeypatch.setattr(audit_repo, "names", names)
    res = client.get("/audit/records/submission/500", headers=ADMIN)
    assert res.status_code == 200, res.text
    body = res.json()
    edited, reviewed = body["items"]
    assert edited["actor_id"] is None and edited["ip"] is None
    # the reviewer is still named; the respondent's name isn't even looked up
    assert reviewed["actor_id"] == 1
    assert asked["employee"] == {1} and body["names"]["employee"] == {"1": "person 1"}

    # a named form's history says who changed the response
    sub.form.settings = {}
    asked.clear()
    assert client.get("/audit/records/submission/500", headers=ADMIN).json()["items"][0]["actor_id"] == 2
