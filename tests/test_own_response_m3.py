"""M3 milestone check, B2 to B4 and E5: what the sender is told came of their
response, that nobody reviews their own, that a review leaves a response alone
while a workflow has it approved, and how many tasks wait for one employee."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from config import FormsEnv
from modules.employees import repository as employees_repo
from modules.employees.model import Employee
from modules.forms import behaviour
from modules.forms.model import Form
from modules.submissions import repository as subs_repo
from modules.submissions import service as submissions
from modules.submissions.model import Submission
from modules.workflow_tasks import repository as tasks_repo
from modules.workflow_tasks.model import WorkflowTask
from modules.workflow_tasks.repository import SenderDecision
from modules.workflows.model import WorkflowInstance
from tests.conftest import REAL_WORKFLOW_DECISIONS, employee_token, make_submission
from tests.rows import rows  # noqa: F401  (a fixture)
from tests.test_review_status_e210 import ADMIN, OTHER_ORG, REVIEWER, response, review  # noqa: F401

SENDER = employee_token(id=2)
AT = datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc)  # the sender may read what was written then
PENDING = SenderDecision("pending", by_workflow_pending=True)


@pytest.fixture
def runs(monkeypatch):
    """What the workflows made of the responses, and how often it was asked."""
    found = SimpleNamespace(decisions={}, asked=[])

    def sender_decisions(db, organisation_id, submission_ids):
        found.asked.append((organisation_id, list(submission_ids)))
        return {i: d for i, d in found.decisions.items() if i in submission_ids}

    monkeypatch.setattr(submissions, "workflow_decisions", REAL_WORKFLOW_DECISIONS)
    monkeypatch.setattr(tasks_repo, "sender_decisions", sender_decisions)
    return found


def read(client, headers, path="/submissions/500"):
    res = client.get(path, headers=headers)
    assert res.status_code == 200, res.text
    return res.json()


# --- B2: what the sender is told ------------------------------------------------------


@pytest.mark.parametrize("status, reason, at, run, expected", [
    (None, None, None, None, None),
    ("in_review", "Photo added", None, None, ("pending", None)),
    ("approved", None, AT, None, ("approved", None)),
    ("rejected", "No photo", AT, None, ("rejected", "No photo")),
    (None, None, None, PENDING, ("pending", None)),
    # what runs may still end otherwise
    ("rejected", "No photo", AT, PENDING, ("pending", None)),
    ("in_review", None, None, SenderDecision("approved", None, AT), ("pending", None)),
    # the later one stands
    ("rejected", "Changed my mind", AT + timedelta(days=1), SenderDecision("approved", None, AT), ("rejected", "Changed my mind")),
    ("approved", None, AT, SenderDecision("rejected", "Too long", AT + timedelta(days=1)), ("rejected", "Too long")),
    (None, None, None, SenderDecision("rejected", "Too long", AT), ("rejected", "Too long")),
    # a workflow rejects without a reason in the review: the approver's comment is it
    ("rejected", None, AT + timedelta(seconds=1), SenderDecision("rejected", "Too long", AT), ("rejected", "Too long")),
    ("approved", None, AT + timedelta(days=1), SenderDecision("rejected", "Too long", AT), ("approved", None)),
])
def test_what_the_sender_is_told(client, response, runs, status, reason, at, run, expected):  # noqa: F811
    sub, _ = response
    sub.review_status, sub.review_reason, sub.reviewed_at = status, reason, at
    runs.decisions = {500: run} if run else {}
    for path in ("/submissions/500", "/submissions/500/detail"):
        found = read(client, SENDER, path)["decision"]
        assert (found and (found["status"], found["reason"])) == expected
        # never by whom
        assert found is None or set(found) == {"status", "reason", "decided_at"}


@pytest.mark.parametrize("anonymous", [False, True])
@pytest.mark.parametrize("since, told", [(timedelta(microseconds=1), False), (timedelta(0), True)])
def test_a_reason_from_before_senders_could_read_it_is_not_shown(
    client, response, runs, monkeypatch, since, told, anonymous,  # noqa: F811
):
    sub, _ = response
    if anonymous:
        _anonymous(sub)
    monkeypatch.setattr(FormsEnv, "SENDER_READS_REASONS_FROM", AT + since)
    monkeypatch.setattr(subs_repo, "list_submissions", lambda db, **kw: [sub])
    monkeypatch.setattr(subs_repo, "count_submissions", lambda db, **kw: 1)
    sub.review_status, sub.review_reason, sub.reviewed_at = "rejected", "He always asks", AT
    for body in (read(client, SENDER), read(client, SENDER, "/submissions/500/detail"),
                 read(client, SENDER, "/submissions/mine")["items"][0]):
        expected = None if anonymous else {"status": "rejected", "reason": "He always asks" if told else None}
        found = body["decision"]
        assert (found and {k: found[k] for k in ("status", "reason")}) == expected
        assert ("He always asks" in str(body)) == (told and not anonymous)
    # who reviews it reads it as before
    assert read(client, REVIEWER)["review"]["reason"] == "He always asks"


def test_the_moment_is_fixed_and_can_be_set(monkeypatch):
    from config import FormsEnv as env

    assert env._moment("NOT_SET_AT_ALL", "2026-12-28T00:00:00+00:00") == datetime(2026, 12, 28, tzinfo=timezone.utc)
    for value, day in (("2026-12-30T00:00:00Z", 30), ("2026-12-30", 30), ("", 28)):
        monkeypatch.setenv("SENDER_READS_REASONS_FROM", value)
        found = env._moment("SENDER_READS_REASONS_FROM", "2026-12-28T00:00:00+00:00")
        assert found == datetime(2026, 12, day, tzinfo=timezone.utc)


def test_a_decision_is_for_the_sender_alone(client, response, runs):  # noqa: F811
    sub, _ = response
    sub.review_status, sub.review_reason, sub.reviewed_at = "rejected", "No photo", AT
    runs.decisions = {500: SenderDecision("rejected", "Too long", AT)}
    for headers in (REVIEWER, ADMIN):
        for path in ("/submissions/500", "/submissions/500/detail"):
            body = read(client, headers, path)
            assert body["decision"] is None and "Too long" not in str(body)
    assert client.get("/submissions/500", headers=OTHER_ORG).status_code == 404


def test_nobody_is_told_of_an_anonymous_response(client, response, runs):  # noqa: F811
    """Not its sender either: what is shown to them must not tell who they are."""
    sub, _ = response
    sub.form.type, sub.form.settings = "questionnaire", {"anonymous": True}
    sub.review_status, sub.review_reason, sub.reviewed_at = "rejected", "No photo", AT
    runs.decisions = {500: SenderDecision("rejected", "Too long", AT)}
    for headers in (SENDER, REVIEWER):
        assert read(client, headers)["decision"] is None


def test_a_list_asks_once_and_not_about_drafts(client, response, runs, monkeypatch):  # noqa: F811
    sub, _ = response
    items = [make_submission(sub.form, id=i, status=status, submitted_at=AT)
             for i, status in ((1, "submitted"), (2, "late"), (3, "in_progress"), (4, "submitted"))]
    monkeypatch.setattr(subs_repo, "list_submissions", lambda db, **kw: items)
    monkeypatch.setattr(subs_repo, "count_submissions", lambda db, **kw: 4)
    runs.decisions = {1: PENDING, 4: SenderDecision("rejected", "Too long", AT)}
    listed = read(client, SENDER, "/submissions/mine")["items"]
    assert [i["decision"] and i["decision"]["status"] for i in listed] == ["pending", None, None, "rejected"]
    assert runs.asked == [(10, [1, 2, 4])]


# --- B3: nobody reviews their own ---------------------------------------------------------


@pytest.mark.parametrize("body", [
    {"status": "in_review"}, {"assignee_id": 5}, {"due_at": None}, {"reason": "It is fine"}, {},
])
@pytest.mark.parametrize("role", [dict(is_admin=True), dict(permissions=["submissions:read"])])
def test_nobody_reviews_their_own_response(client, db, response, body, role):  # noqa: F811
    sub, told = response
    res = review(client, body, employee_token(id=2, **role))
    assert (res.status_code, res.json()["error"]) == (403, "submissions.review_own")
    assert sub.review_status is None and sub.review_assignee_id is None and db.added == told == []


def test_not_even_who_made_the_form(client, response):  # noqa: F811
    sub, _ = response
    sub.form.created_by = 2
    res = review(client, {"status": "in_review"}, {**SENDER, "Accept-Language": "ar"})
    assert (res.status_code, res.json()["error"]) == (403, "submissions.review_own")
    assert res.json()["detail"] == "لا يمكنك مراجعة ردك بنفسك"


def _anonymous(sub, sender=2):
    """Sent on an anonymous form: only the keyed stand-in is stored."""
    sub.form.type, sub.form.settings = "questionnaire", {"anonymous": True}
    sub.user_id, sub.respondent_key = None, behaviour.respondent_key(sub.form_id, "employee", sender)


def test_on_an_anonymous_response_only_its_sender_is_refused(client, response):  # noqa: F811
    sub, _ = response
    _anonymous(sub)
    res = review(client, {"status": "in_review"}, employee_token(id=2, is_admin=True))
    assert (res.status_code, res.json()["error"]) == (403, "submissions.review_own")
    # who can't review anything learns nothing they didn't know
    assert review(client, {"status": "in_review"}, SENDER).json()["error"] == "submissions.review_denied"
    res = review(client, {"status": "in_review"})
    assert res.status_code == 200 and "user_id" not in (res.json()["review"] or {}) and res.json()["user_id"] is None


def test_assigning_a_suspect_does_not_tell_who_sent_it(client, response):  # noqa: F811
    """12 reviews another unit. Taken for having sent it, they would be accepted."""
    sub, told = response
    for sender in (12, 3):
        _anonymous(sub, sender)
        res = review(client, {"assignee_id": 12})
        assert (res.status_code, res.json()["error"]) == (422, "submissions.review_assignee_invalid")
    assert told == []


# --- B4: a workflow has it approved ---------------------------------------------------------


@pytest.mark.parametrize("now, to", [(None, "in_review"), ("in_review", "approved"), ("in_review", "rejected"),
                                     ("rejected", "in_review")])
def test_the_status_is_the_workflow_s_while_it_asks(client, db, response, runs, now, to):  # noqa: F811
    sub, _ = response
    sub.review_status = now
    runs.decisions = {500: PENDING}
    assert read(client, REVIEWER)["review"]["by_workflow"] is True
    res = review(client, {"status": to, "reason": "Fine"})
    assert (res.status_code, res.json()["error"]) == (409, "submissions.review_by_workflow")
    assert sub.review_status == now and db.added == []
    # once it is over it can be changed by hand again
    runs.decisions = {500: SenderDecision("approved", None, AT)}
    res = review(client, {"status": to, "reason": "Fine"})
    assert res.status_code == 200 and res.json()["review"]["by_workflow"] is False


def test_who_reviews_it_and_by_when_can_still_change(client, response, runs):  # noqa: F811
    sub, _ = response
    sub.review_status = "in_review"
    runs.decisions = {500: PENDING}
    # as the panel sends it, with the status it shows
    res = review(client, {"status": "in_review", "assignee_id": 5, "due_at": "2030-01-01T09:00:00Z"})
    assert res.status_code == 200, res.text
    assert sub.review_assignee_id == 5 and sub.review_due_at.year == 2030
    assert res.json()["review"]["by_workflow"] is True


@pytest.mark.parametrize("anonymous", [False, True])
def test_assigning_somebody_leaves_the_review_to_the_workflow(client, response, runs, anonymous):  # noqa: F811
    """Put in review here, it would stay "pending" for the sender after the
    workflow's end."""
    sub, _ = response
    if anonymous:
        _anonymous(sub)
    runs.decisions = {500: PENDING}
    res = review(client, {"assignee_id": 5, "due_at": "2030-01-01T09:00:00Z"})
    assert res.status_code == 200, res.text
    assert (sub.review_status, sub.review_assignee_id) == (None, 5)
    runs.decisions = {500: SenderDecision("approved", None, AT)}
    found = read(client, SENDER)["decision"]
    assert found is None if anonymous else found["status"] == "approved"
    # without a workflow it does put it in review
    sub.review_assignee_id = None
    assert review(client, {"assignee_id": 5}).json()["review"]["status"] == "in_review"


def test_the_workflow_is_asked_about_with_the_response_locked(client, response, runs, monkeypatch):  # noqa: F811
    steps = []
    monkeypatch.setattr(subs_repo, "lock_submission", lambda db, sid: steps.append("lock"))
    monkeypatch.setattr(tasks_repo, "sender_decisions", lambda *a: steps.append("workflows") or {})
    review(client, {"status": "in_review"})
    assert steps[:2] == ["lock", "workflows"]


# --- E5: how many tasks wait for them ---------------------------------------------------------

EDITOR = dict(permissions=["employees:update"], unit_id=40, assigned_unit_ids=[40])


@pytest.fixture
def staff(rows):  # noqa: F811
    """3 and 4 hold role 5 in unit 40; 6 is alone with role 7 there."""
    rows.tables(Employee, WorkflowTask, WorkflowInstance, Submission, Form)
    people = {i: dict(id=i, organisation_id=10, unit_id=40, role_id=role, is_active=active,
                      refresh_tokens=None, assigned_units=None)  # SQLite has no arrays
              for i, role, active in ((2, 9, True), (3, 5, True), (4, 5, True), (5, 7, False), (6, 7, True))}
    rows.add(Employee, *people.values())
    rows.add(Form, dict(id=7, organisation_id=10, type="questionnaire", settings={}),
             dict(id=8, organisation_id=10, type="questionnaire", settings={"anonymous": True}))
    rows.add(Submission, dict(id=500, form_id=7), dict(id=501, form_id=8))
    rows.add(WorkflowInstance, dict(id=1, organisation_id=10, submission_id=500, requester_id=2),
             dict(id=2, organisation_id=10, submission_id=501, requester_id=2),
             dict(id=9, organisation_id=10, submission_id=501, requester_id=None))  # always was anonymous
    return rows


def _task(id, **values):
    return {"id": id, "organisation_id": 10, "instance_id": 1, "kind": "approval", "status": "open",
            "trace": {"kind": "employee"}, **values}


def _count(staff, employee_id):
    with staff.session() as db:
        return employees_repo.count_open_tasks(db, db.get(Employee, employee_id))


def test_what_waits_for_one_employee(staff):
    staff.add(
        WorkflowTask, _task(1, assignee_id=3), _task(2, assignee_id=3, status="pending"),
        _task(3, assignee_id=3, status="done"), _task(4, assignee_id=3, status="cancelled"),
        _task(5, assignee_id=4), _task(6, assignee_id=3, organisation_id=20),
        _task(7, role_id=5, unit_id=40),  # 3 and 4 can both take it
        _task(8, role_id=7, unit_id=40),  # only 6 can: 5 is deactivated
        _task(9, role_id=7, unit_id=50), _task(10, role_id=7, unit_id=40, assignee_id=3),
    )
    assert {i: _count(staff, i) for i in (2, 3, 4, 5, 6)} == {2: 0, 3: 3, 4: 1, 5: 0, 6: 1}


@pytest.mark.parametrize("task, employee_id", [
    (dict(kind="revision", trace={"kind": "requester"}), 2),
    (dict(kind="task", trace={"kind": "requester"}), 2),
    (dict(trace={"kind": "manager", "of": "requester"}), 3),
])
def test_the_number_does_not_tell_who_sent_an_anonymous_response(staff, task, employee_id):
    staff.add(WorkflowTask, _task(1, assignee_id=employee_id, instance_id=2, **task))
    assert _count(staff, employee_id) == 0
    staff.add(WorkflowTask, _task(2, assignee_id=employee_id, instance_id=1, **task))
    # asked by name: the number would say what the task doesn't (E4.2)
    staff.add(WorkflowTask, _task(3, assignee_id=employee_id, instance_id=2))
    assert _count(staff, employee_id) == 1
    staff.add(WorkflowTask, _task(4, assignee_id=employee_id, instance_id=9))  # nobody knew who sent this one
    assert _count(staff, employee_id) == 2


def test_a_colleague_who_can_not_do_it_does_not_count(staff):
    """3 and 4 hold the role. What only one of them can do waits for that one."""
    staff.add(Submission, dict(id=502, form_id=7, subject_employee_id=4), dict(id=503, form_id=7))
    staff.add(WorkflowInstance, dict(id=3, organisation_id=10, submission_id=502, requester_id=2),
              dict(id=4, organisation_id=10, submission_id=503, requester_id=4))
    pool = dict(role_id=5, unit_id=40)
    staff.add(WorkflowTask, _task(1, instance_id=3, **pool))  # about 4
    assert (_count(staff, 3), _count(staff, 6)) == (1, 0)
    staff.add(WorkflowTask, _task(2, instance_id=4, **pool))  # 4 sent it, and can't approve it
    assert _count(staff, 3) == 2
    staff.add(WorkflowTask, _task(3, instance_id=4, kind="task", **pool))  # but can do another task
    assert _count(staff, 3) == 2


@pytest.mark.parametrize("requester", [4, None])
def test_nor_does_the_number_say_that_a_colleague_sent_an_anonymous_one(staff, requester):
    """4 sent it and can't approve it: counted for 3, it would say so. Known
    to the workflow (the form was made anonymous since) or not."""
    staff.add(Submission, dict(id=502, form_id=8))
    staff.add(WorkflowInstance, dict(id=3, organisation_id=10, submission_id=502, requester_id=requester))
    staff.add(WorkflowTask, _task(1, instance_id=3, role_id=5, unit_id=40, trace={"kind": "role", "unit_id": 40}))
    assert _count(staff, 3) == 0
    # that it is about 4 says nothing of who sent it, but whose tasks a known
    # sender's response has isn't told at all (E4.2)
    with staff.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE submissions SET subject_employee_id = 4 WHERE id = 502")
    assert _count(staff, 3) == (0 if requester else 1)


def test_an_escalation_is_not_counted_on_an_anonymous_response(staff):
    moved = {"kind": "employee", "reassigned": [{"from": 6, "to": 3, "by": None}]}
    staff.add(WorkflowTask, _task(1, assignee_id=3, instance_id=2, trace=moved), _task(2, assignee_id=3, trace=moved))
    assert _count(staff, 3) == 1
    staff.add(WorkflowTask, _task(3, assignee_id=3, instance_id=2, trace={
        **moved, "reassigned": [*moved["reassigned"], {"from": 3, "to": 3, "by": 9}]}))
    assert _count(staff, 3) == 1
    staff.add(WorkflowTask, _task(4, assignee_id=3, instance_id=9, trace=moved))
    assert _count(staff, 3) == 2


def test_the_count_as_postgres_reads_it():
    from sqlalchemy.dialects import postgresql

    asked = []
    db = SimpleNamespace(execute=lambda stmt: asked.append(stmt) or SimpleNamespace(scalar_one=lambda: 0))
    employees_repo.count_open_tasks(db, Employee(id=3, organisation_id=10, unit_id=40, role_id=5, is_active=True))
    sql = " ".join(str(asked[0].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})).split())
    # every part looks at the task being counted, not at all of them
    assert sql.count("FROM workflow_tasks") == 1 and "FROM workflow_tasks," not in sql
    assert "submissions.subject_employee_id = employees.id" in sql
    assert "workflow_instances.requester_id IS NULL" in sql


def test_only_who_may_edit_the_account_is_told(client, monkeypatch):
    from modules.employees import service

    person = Employee(id=3, organisation_id=10, unit_id=40, role_id=5, is_active=True)
    monkeypatch.setattr(employees_repo, "get_employee", lambda db, eid: person if eid == 3 else None)
    monkeypatch.setattr(employees_repo, "count_open_tasks", lambda db, employee: 4)
    role = SimpleNamespace(is_system=False, role_permissions=[])
    monkeypatch.setattr(service, "ensure_role_in_organisation", lambda db, role_id, organisation_id: role)

    def ask(employee_id=3, **who):
        return client.get(f"/employees/{employee_id}/open-tasks", headers=employee_token(**{**EDITOR, **who}))

    assert (ask().status_code, ask().json()) == (200, {"count": 4})
    assert ask(permissions=["employees:read"]).status_code == 403
    missing = ask(employee_id=99)
    assert missing.status_code == 404
    # another organisation's admin, and another unit's: as one who doesn't exist
    for who in (dict(organisation_id=20, is_admin=True), dict(assigned_unit_ids=[50])):
        assert (ask(**who).status_code, ask(**who).json()) == (404, missing.json())
    # an account stronger than one's own
    role.is_system = True
    assert (ask().status_code, ask().json()["error"]) == (403, "employees.admin_admin_only")
