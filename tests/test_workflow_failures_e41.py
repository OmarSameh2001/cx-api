"""E4.1: what becomes of a run that stopped: the admins are told (engine.stop),
and a person cancels it or starts it again (modules/workflow_instances), over
HTTP on the SQLite of workflow_world.py."""

import ast
import pathlib
from datetime import datetime, timezone

import pytest
from sqlalchemy.dialects import postgresql

import db as database
import main
from common import i18n
from modules.employees import repository as employees_repo
from modules.notifications import repository as notifications_repo
from modules.notifications import service as notifications
from modules.notifications import templates
from modules.retention import repository as retention_repo
from modules.submissions import service as submissions_service
from modules.workflow_instances import repository, service
from modules.workflows import context, messages
from modules.workflows import repository as workflows_repo
from tests.test_workflow_tasks_e35 import (
    HOLDS_HR, HR, approval, asks, decide, make_anonymous, office, signed, someone, start, tasks,  # noqa: F401
)
from tests.workflow_world import (
    ORG, OTHER, SECRET, document, node, straight, world,  # noqa: F401  (a fixture)
)

READ, PUBLISH = "workflows:read", "workflows:publish"
ADMIN = 4
NOW = datetime(2026, 12, 24, 9, tzinfo=timezone.utc)


@pytest.fixture
def runs(office, monkeypatch):  # noqa: F811
    office.admins = [ADMIN]
    for module in (service, notifications):
        monkeypatch.setattr(module, "_now", lambda: office.now)
    with office.engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE employees (id INTEGER, organisation_id INTEGER, unit_id INTEGER, "
                                    "role_id INTEGER, is_active BOOLEAN)")
        for p in office.people.values():
            connection.exec_driver_sql("INSERT INTO employees VALUES (?, ?, ?, ?, ?)",
                                       (p.id, p.organisation_id, p.unit_id, p.role_id, p.is_active))
    return office


def ask(world, method, path="", who=3, *permissions, locale="en"):  # noqa: F811
    headers = {**signed(world, who, *(permissions or (READ, PUBLISH))), "Accept-Language": locale}
    return world.client.request(method, f"/workflow-instances{path}", headers=headers)


def ok(answer):
    assert answer.status_code == 200, answer.text
    return answer.json()


def refused(answer, status, code):
    assert (answer.status_code, answer.json()["error"]) == (status, code), answer.text


def stopped(world, submission=500):  # noqa: F811
    """A run that found nobody to approve."""
    world.publish(asks({**approval(someone(5)), "name": "Manager"}), number=submission)
    world.event(submission=submission, id=submission)
    world.run()
    return world.instances[-1]


# --- the alert ---


def test_the_admins_and_who_published_it_are_told(runs):
    runs.publish(asks(approval(someone(5))))
    with runs.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE workflow_versions SET published_by = 3")
    runs.event()
    runs.run()
    assert [(n.recipient_id, n.template, n.link) for n in runs.told] == [
        (3, "workflow.stopped", "/workflow/runs"), (ADMIN, "workflow.stopped", "/workflow/runs"),
    ]
    assert runs.told[0].params == {
        "workflow": "W1", "step": "W1", "run_error": "no_approver", "submission_id": 500,
        "workflow_id": 1, "node_id": "ask",
    }


@pytest.mark.parametrize("locale", ["en", "ar"])
def test_it_says_why_in_the_reader_s_words(locale):
    params = {"workflow": "Leave", "step": "Manager", "run_error": "no_approver", "submission_id": 5}
    text = templates.render("workflow.stopped", params, locale)
    assert "Leave" in text.title and "Manager" in text.body
    assert i18n.t("workflow_errors.no_approver", locale) in text.body and "no_approver" not in text.body


def test_not_the_one_the_response_is_about(runs):
    runs.submission.subject_employee_id = ADMIN
    stopped(runs)
    assert runs.told == []


def test_once_an_hour_for_the_same_reason_at_the_same_step(runs):
    for id in (501, 502, 503):
        runs.respond(id)
    stopped(runs)
    runs.later(minutes=59)
    stopped(runs, 501)
    assert len(runs.told) == 1
    runs.later(hours=1, seconds=1)
    stopped(runs, 502)
    assert len(runs.told) == 2
    # for another reason, at once
    runs.publish(straight(node("w", "wait", until={"var": "q.why"})), number=9)
    runs.event(submission=503, id=9)
    runs.run()
    assert [n.params["run_error"] for n in runs.told] == ["no_approver", "no_approver", "rule_failed"]


def test_whoever_was_not_told_then_is_told_now(runs):
    """The throttle goes by person: a run that told nobody silences nobody."""
    for id in (501, 502):
        runs.respond(id)
    runs.submission.subject_employee_id = ADMIN
    stopped(runs)
    assert runs.told == []  # it is about them
    stopped(runs, 501)
    assert [n.recipient_id for n in runs.told] == [ADMIN]
    runs.admins = [3, ADMIN]
    stopped(runs, 502)
    assert [n.recipient_id for n in runs.told] == [ADMIN, 3]


def test_what_was_told_is_looked_for_in_the_organisation():
    db = Recorder()
    params = {"workflow_id": 1, "node_id": None}
    assert notifications_repo.told_since(
        db, organisation_id=ORG, employee_ids=[4], template="workflow.stopped", since=NOW, params=params,
    ) == set()
    assert "notifications.organisation_id = 10 AND notifications.recipient_id IN (4)" in db.sql[0]


def test_the_api_does_not_give_out_what_tells_stops_apart(runs):
    from modules.notifications.dto import NotificationRead

    assert not {"params", "workflow_id", "node_id"} & set(NotificationRead.model_fields)


def test_one_that_cannot_be_sent_still_leaves_it_failed(runs, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError(SECRET)

    monkeypatch.setattr(notifications, "notify", fail)
    one = stopped(runs)
    assert (one.status, one.error) == ("failed", "no_approver") and len(runs.log("workflow.instance_failed")) == 1


def test_that_nobody_was_found_is_not_told_of_who_must_not_be_known(runs):
    assert stopped(runs).requester_id == 2
    runs.respond(501)
    runs.publish(asks(approval(someone(5))), id=2)
    # sent by name, and made anonymous before the workflow got there
    runs.event(submission=501, id=78)
    make_anonymous(runs)
    runs.run()
    assert runs.told[-1].params["run_error"] == "not_told"
    assert {r["error"] for r in ok(ask(runs, "GET", "/stuck"))["items"]} == {"not_told"}


def test_every_reason_has_words():
    here = pathlib.Path(messages.__file__).parent
    codes = set()
    for path in [*here.glob("*.py"), here.parent / "workflow_instances" / "service.py", pathlib.Path(retention_repo.__file__)]:
        for call in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            name = getattr(call.func, "id", getattr(call.func, "attr", None)) if isinstance(call, ast.Call) else None
            if name in ("StepFailed", "_failed", "stop", "_ask", "_seats"):
                given = [*call.args, *(k.value for k in call.keywords if k.arg == "code")]
                codes |= {a.value for a in given if isinstance(a, ast.Constant) and isinstance(a.value, str)}
    codes -= {"approval", "task", "form", "any"}
    assert {"no_approver", "no_assignee", "worker_stopped", "sub_workflow_cancelled", "too_deep"} <= codes
    words = {c.removeprefix("workflow_errors.") for c in i18n.codes() if c.startswith("workflow_errors.")}
    assert words == codes | {"not_told", "table_step_failed"} and context._ABOUT_PEOPLE <= codes


class Recorder:
    def __init__(self):
        self.sql = []

    def execute(self, stmt):
        self.sql.append(str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})))
        return self

    def scalars(self):
        return self

    def all(self):
        return []


def test_who_is_told_is_of_the_organisation_and_active():
    db = Recorder()
    assert employees_repo.ids_who_mend_workflows(db, ORG, published_by=7) == []
    [sql] = db.sql
    assert "employees.organisation_id = 10 AND employees.is_active IS true" in sql
    assert "roles.is_system IS true OR employees.id = 7 AND (EXISTS" in sql
    assert "permissions.resource = 'workflows' AND permissions.action = 'read'" in sql


# --- starting it again ---


def test_a_step_that_can_work_now_goes_on(runs):
    one = stopped(runs)
    refused(ask(runs, "POST", f"/{one.id}/retry", 3, READ), 403, "auth.permissions_missing")
    said = len(runs.announced)
    read = ok(ask(runs, "POST", f"/{one.id}/retry"))
    assert len(runs.announced) == said + 1  # a chart of failed runs (T4.7.6)
    assert (read["status"], read["error"], read["finished_at"], read["can_retry"]) == ("running", None, None, False)
    runs.run()
    assert runs.instance.status == "failed"  # nobody yet
    runs.people[5].is_active = True
    ok(ask(runs, "POST", f"/{one.id}/retry"))
    runs.run()
    [task] = tasks(runs)
    assert (runs.instance.status, task.assignee_id, task.status) == ("waiting", 5, "open")
    assert [(e.actor_id, e.data["error"]) for e in runs.log("workflow.instance_retried")] == [(3, "no_approver")] * 2
    refused(ask(runs, "POST", f"/{one.id}/retry"), 409, "workflow_instances.not_failed")


def test_people_who_were_still_being_asked_are_asked_again(runs):
    start(runs, asks(approval(someone(3), someone(4), mode="sequential")))
    runs.people[4].is_active = False
    assert decide(runs, 3, tasks(runs)[0].id).status_code == 200
    runs.run()
    assert (runs.instance.status, runs.instance.error) == ("failed", "no_approver")
    runs.people[4].is_active = True
    ok(ask(runs, "POST", "/1/retry"))
    runs.run()
    assert [(t.assignee_id, t.status) for t in tasks(runs)] == [
        (3, "done"), (4, "cancelled"), (3, "open"), (4, "pending"),
    ]


def test_what_people_had_decided_stands(runs):
    doc = document(
        approval(), node("w", "wait", until={"var": "q.why"}), node("done", "end"),
        links=[("t", "next", "ask"), ("ask", "approved", "w", 1), ("ask", "rejected", "done"), ("w", "next", "done")],
    )
    start(runs, doc)
    # the way out was taken as often as it may be: the settled step itself stops
    runs.change(passes={"e0": 1, "e1": 1})
    decide(runs, 3, tasks(runs)[0].id)
    runs.run()
    assert (runs.instance.error, runs.instance.current_node_id) == ("max_passes", "ask")
    runs.change(passes={"e0": 1})
    ok(ask(runs, "POST", "/1/retry"))
    runs.run()
    assert len(tasks(runs)) == 1 and runs.instance.current_node_id == "w"


@pytest.mark.parametrize("error", ["port_unconnected", "node_missing", "return_in_sub", "too_deep"])
def test_not_when_it_would_only_stop_there_again(runs, error):
    one = stopped(runs)
    runs.change(error=error)
    assert ok(ask(runs, "GET", f"/{one.id}"))["can_retry"] is False
    refused(ask(runs, "POST", f"/{one.id}/retry"), 409, "workflow_instances.cannot_retry")
    assert ok(ask(runs, "GET", f"/{one.id}"))["can_cancel"] is True


def test_a_loop_that_ran_out_is_counted_from_the_start(runs):
    start(runs, asks(approval(someone(3))))
    runs.change(status="failed", error="max_passes", error_node_id="ask", passes={"e0": 1, "e1": 1})
    ok(ask(runs, "POST", "/1/retry"))
    assert runs.instance.passes == {}
    runs.change(status="failed", error="no_approver", passes={"e0": 1})
    ok(ask(runs, "POST", "/1/retry"))
    assert runs.instance.passes == {"e0": 1}  # another error keeps the count


def test_a_wait_that_is_tried_again_keeps_its_time(runs):
    from modules.workflows import engine

    start(runs, straight(node("w", "wait", duration={"amount": 2, "unit": "days"})))
    due = runs.instance.wake_at
    with database.organisation_session(ORG) as db:
        engine.stop(db, workflows_repo.lock_instance(db, 1, ORG), "worker_stopped")
        db.commit()
    assert ok(ask(runs, "GET", "/1"))["wake_at"] is None  # it won't go on by itself
    runs.later(days=1)
    ok(ask(runs, "POST", "/1/retry"))
    runs.run()
    assert (runs.instance.status, runs.instance.wake_at) == ("waiting", due)


@pytest.mark.parametrize("path", ["/1/cancel", "/1/retry"])
def test_the_response_is_read_again_once_it_is_held(runs, monkeypatch, path):
    """Retention may have been at it while the request waited for the lock:
    what was loaded before says nothing then."""
    stopped(runs)
    order = []
    lock = service.submissions_repository.lock_submission
    monkeypatch.setattr(service.submissions_repository, "lock_submission", lambda db, id: (
        order.append("lock"), lock(db, id))[1])
    monkeypatch.setattr(database.Session, "expire_all", lambda self: order.append("forget"))
    ok(ask(runs, "POST", path))
    assert order[:2] == ["lock", "forget"]


def test_not_once_its_response_was_anonymised(runs):
    one = stopped(runs)
    runs.submission.anonymised_at = runs.now
    assert ok(ask(runs, "GET", f"/{one.id}"))["can_retry"] is False
    refused(ask(runs, "POST", f"/{one.id}/retry"), 409, "workflow_instances.anonymised")


# --- stopping it for good ---


def test_cancelling_leaves_nothing_open(runs):
    deadline = {"amount": 1, "unit": "hours", "clock": "calendar"}
    start(runs, asks(approval(someone(3), someone(4), mode="sequential", deadline=deadline)))
    assert tasks(runs)[0].timer_at is not None
    read = ok(ask(runs, "GET", "/1"))
    assert (read["open_tasks"], read["can_cancel"], read["step"]) == (
        1, True, {"node_id": "ask", "title": "", "type": "approval"},
    )
    read = ok(ask(runs, "POST", "/1/cancel"))
    assert (read["status"], read["open_tasks"], read["can_cancel"], read["can_retry"]) == ("cancelled", 0, False, False)
    assert [(t.status, t.timer_at) for t in tasks(runs)] == [("cancelled", None)] * 2
    [entry] = runs.log("workflow.instance_cancelled")
    assert entry.actor_id == 3 and entry.data["node"] == "ask"
    # again: nothing more
    assert ok(ask(runs, "POST", "/1/cancel"))["finished_at"] == read["finished_at"]
    assert len(runs.log("workflow.instance_cancelled")) == 1 and runs.instance.finished_at is not None
    runs.later(days=2)
    assert runs.run() == {**runs.run()} and runs.instance.status == "cancelled"
    assert decide(runs, 3, tasks(runs)[0].id).status_code == 409


def test_what_can_be_cancelled(runs):
    one = stopped(runs)
    assert ok(ask(runs, "POST", f"/{one.id}/cancel"))["status"] == "cancelled"
    refused(ask(runs, "POST", f"/{one.id}/retry"), 409, "workflow_instances.not_failed")
    runs.publish(straight(), id=2)
    runs.event(id=78)
    runs.run()
    refused(ask(runs, "POST", "/2/cancel"), 409, "workflow_instances.not_cancellable")
    for path in ("/2/cancel", "/1/retry"):  # to stop or start one, one must be able to see it
        for one in (READ, PUBLISH):
            refused(ask(runs, "POST", path, 3, one), 403, "auth.permissions_missing")


def test_a_worker_that_had_taken_its_step_does_nothing(runs):
    from modules.workflows import engine

    runs.publish(straight(node("w", "wait", duration={"amount": 1, "unit": "days"})))
    runs.event()
    claimed = engine.repository.lock_claimed_instance

    def cancelled_meanwhile(db, instance_id, organisation_id, **claim):
        runs.change(status="cancelled")
        return claimed(db, instance_id, organisation_id, **claim)

    runs.monkeypatch.setattr(engine.repository, "lock_claimed_instance", cancelled_meanwhile)
    assert runs.run()["skipped"] == 1 and runs.instance.step_number == 0


# --- the lists ---


def test_the_list_says_where_each_stands_and_nothing_of_the_answers(runs):
    stopped(runs)
    body = ask(runs, "GET", "", 3, READ)
    [run] = ok(body)["items"]
    assert (run["workflow_name"], run["version"], run["form_name"], run["submission_id"]) == ("W1", 500, "Leave", 500)
    assert (run["status"], run["error"]) == ("failed", "no_approver")
    assert run["error_message"] == i18n.t("workflow_errors.no_approver", "en")
    assert ok(ask(runs, "GET", "", 3, READ, locale="ar"))["items"][0]["error_message"] == i18n.t(
        "workflow_errors.no_approver", "ar")
    assert SECRET not in body.text and "P2" not in body.text
    assert not {"requester", "fields", "decisions", "route"} & set(run)
    assert ok(ask(runs, "GET", "?status=waiting"))["items"] == [] == ok(ask(runs, "GET", "?workflow_id=2"))["items"]
    assert ok(ask(runs, "GET", "?status=failed&workflow_id=1"))["total"] == 1
    detail = ok(ask(runs, "GET", "/1", 3, READ))
    assert (detail["can_cancel"], detail["can_retry"], detail["children"]) == (False, False, [])


def stuck(world):  # noqa: F811
    return [(r["id"], r["reason"]) for r in ok(ask(world, "GET", "/stuck"))["items"]]


def test_only_what_does_not_go_on_is_stuck(runs):
    start(runs, asks(approval()))
    assert stuck(runs) == []
    with runs.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE employees SET is_active = 0 WHERE id = 3")
    assert stuck(runs) == [(1, "nobody")]


def test_a_role_nobody_holds_any_more_is_stuck(runs):
    start(runs, asks(approval(HOLDS_HR)))
    assert stuck(runs) == []
    with runs.engine.begin() as connection:
        connection.exec_driver_sql(f"UPDATE employees SET role_id = 5 WHERE role_id = {HR} AND unit_id = 40")
    assert stuck(runs) == [(1, "nobody")]


@pytest.mark.parametrize("values", [
    {"status": "running", "available_at": -16}, {"status": "waiting", "wake_at": -16, "round": None},
])
def test_a_step_that_should_have_been_taken_is_late(runs, values):
    from datetime import timedelta

    start(runs, asks(approval()))
    values = {k: runs.now + timedelta(minutes=v) if k.endswith("_at") else v for k, v in values.items()}
    runs.change(**values)
    assert stuck(runs) == [(1, "late")]
    runs.later(minutes=-2)
    assert stuck(runs) == []


# --- who may see it ---


PATHS = [("GET", "/1"), ("GET", "/1/path"), ("POST", "/1/cancel"), ("POST", "/1/retry")]


@pytest.mark.parametrize("method, path", PATHS)
def test_another_organisation_s_run_is_a_404(runs, method, path):
    stopped(runs)
    refused(ask(runs, method, path, 90), 404, "workflows.instance_not_found")
    assert runs.client.request(method, f"/workflow-instances{path}").status_code == 401
    assert runs.instance.status == "failed"


def test_another_organisation_lists_none_of_them(runs):
    stopped(runs)
    for path in ("", "/stuck"):
        assert ok(ask(runs, "GET", path, 90)) == {"items": [], "total": 0, "limit": 50, "offset": 0}
        assert runs.client.get(f"/workflow-instances{path}").status_code == 401
        refused(ask(runs, "GET", path, 3, "workflow_tasks:read"), 403, "auth.permissions_missing")


def test_every_endpoint_is_in_these_tests():
    paths = {(m, r.path) for r in main.app.routes if r.path.startswith("/workflow-instances") for m in r.methods}
    assert len(paths) == len(PATHS) + 2


@pytest.mark.parametrize("method, path", PATHS)
def test_whoever_the_response_is_about_is_not_told_of_it(runs, monkeypatch, method, path):
    stopped(runs)
    monkeypatch.setattr(submissions_service, "is_kept_from_subject", lambda db, submission, employee: employee.id == 3)
    refused(ask(runs, method, path), 404, "workflows.instance_not_found")
    assert ok(ask(runs, "GET", "/1", 4))["id"] == 1


def test_nor_in_a_list(runs):
    stopped(runs)
    with runs.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE submissions SET subject_employee_id = 3")
    for path in ("", "/stuck"):
        assert ok(ask(runs, "GET", path)) == {"items": [], "total": 0, "limit": 50, "offset": 0}
        assert ok(ask(runs, "GET", path, 4))["total"] == 1
