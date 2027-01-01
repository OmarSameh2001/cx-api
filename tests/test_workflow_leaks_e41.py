"""E4.1: what the runs, their tasks and the log don't say. Who sent an
anonymous response, or the one a form step got, can't be worked out from a
name, a step or a time, and nobody reads a condition on another response."""

from datetime import timedelta

import pytest

from modules.audit import repository as audit_repo
from modules.forms import repository as forms_repo
from modules.workflows import context
from tests.test_form_steps_e41 import (
    COVER, begin, begun, desk, due, send,  # noqa: F401  (desk and due are fixtures)
)
from tests.test_sender_leaks_e37 import events, history
from tests.test_sub_workflows_e41 import BELOW, calls
from tests.test_workflow_failures_e41 import Recorder, ask, ok, runs, stopped, stuck  # noqa: F401  (runs is a fixture)
from tests.test_workflow_tasks_e35 import (
    A, HOLDS_HR, HR, R, approval, asks, call, make_anonymous, office, reassign, someone, start, tasks,  # noqa: F401
)
from tests.workflow_world import ORG, document, node, straight, tell, world  # noqa: F401  (a fixture)

READ = "workflows:read"
TIMES = ("opened_at", "due_at", "overdue_at", "decided_at")
MANAGER = {"kind": "manager"}


@pytest.fixture
def log(desk, monkeypatch):  # noqa: F811
    """The desk of the form steps, with what the audit log reads."""
    with desk.engine.begin() as connection:
        for table, column in (("submissions", "customer_id INTEGER"), ("submissions", "contact TEXT"),
                              ("submissions", "respondent_key TEXT"), ("forms", "organisation_id INTEGER")):
            connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {column}")
        connection.exec_driver_sql("UPDATE forms SET organisation_id = 10")
    desk.asked = []
    monkeypatch.setattr(audit_repo, "names", lambda db, *, organisation_id, wanted: (
        desk.asked.append(wanted["employee"]) or {"employee": {i: f"P{i}" for i in wanted["employee"]}}
    ))
    monkeypatch.setattr(audit_repo, "readable_responses", lambda db, ids, **who: set(ids))
    return desk


def seen(world, who, task, *permissions):  # noqa: F811
    """The task as a page, in a list and in its history."""
    page = call(world, who, "GET", f"/{task.id}", None, *permissions)
    listed = [i for q in ("?scope=all", "?scope=all&status=done") for i in call(
        world, who, "GET", q, None, *permissions).json().get("items", []) if i["id"] == task.id]
    past = call(world, who, "GET", f"/{task.id}/history", None, *permissions)
    assert page.status_code == past.status_code == 200, page.text
    [entry] = [e for e in past.json() if e["task_id"] == task.id]
    return page.json(), listed, entry


# --- L1: the step's own form is anonymous now, or gone ---


@pytest.mark.parametrize("gone", [False, True])
def test_nobody_reads_who_answered_a_form_that_is_anonymous_now(desk, due, gone):  # noqa: F811
    assert reassign(desk, due.id, 3).status_code == 200
    before, _, _ = seen(desk, 8, due, READ)
    assert (before["assignee"]["id"], len(before["why"]["reassigned"])) == (3, 1) and before["opened_at"]
    send(desk, begun(desk, 3, due))
    desk.other.settings, desk.form_gone = {} if gone else {"anonymous": True}, gone
    page, listed, entry = seen(desk, 8, due, READ)
    assert len(listed) == 1
    for shown in (page, *listed, entry):
        assert shown["assignee"] is None and [shown[t] for t in TIMES] == [None] * 4
        assert "P3" not in str(shown) and "P4" not in str(shown)
    assert (entry["decided_by"], page["form_step"], page["why"]["path"], page["why"]["reassigned"]) == (None, None, [], [])
    # whoever did it still sees their own
    page, _, entry = seen(desk, 3, due)
    assert (page["assignee"]["id"], page["form_step"]["form_id"], entry["decided_by"]["id"]) == (3, 8, 3)
    assert page["decided_at"] and len(page["why"]["reassigned"]) == 1


def test_the_path_to_them_is_not_told_either(desk):  # noqa: F811
    task = begin(desk, {"kind": "manager", "levels": 2})
    assert seen(desk, 8, task, READ)[0]["why"]["path"] != []
    desk.other.settings = {"anonymous": True}
    assert seen(desk, 8, task, READ)[0]["why"]["path"] == []
    assert seen(desk, task.assignee_id, task)[0]["why"]["path"] != []


def test_a_role_s_form_stays_usable(desk):  # noqa: F811
    """Whoever may take it sees what it is, though its form is anonymous now."""
    task = begin(desk, HOLDS_HR)
    desk.other.settings = {"anonymous": True}
    page = call(desk, 6, "GET", f"/{task.id}").json()
    assert page["form_step"]["form_id"] == 8 and page["opened_at"] and page["can_claim"]
    assert seen(desk, 4, task, READ)[0]["form_step"] is None


def test_giving_it_to_who_has_it_does_not_say_so(desk):  # noqa: F811
    task = begin(desk)
    log = len(desk.log("workflow.task_reassigned"))
    assert reassign(desk, task.id, 3).status_code == 200
    assert len(desk.log("workflow.task_reassigned")) == log  # nothing changed
    desk.other.settings = {"anonymous": True}
    assert reassign(desk, task.id, 3).status_code == 200
    assert len(desk.log("workflow.task_reassigned")) == log + 1


def test_a_page_of_tasks_asks_once_for_its_forms(desk, monkeypatch):  # noqa: F811
    desk.respond(501)
    begin(desk)
    desk.event(submission=501, id=78)
    desk.run()
    asked, described = [], forms_repo.described
    monkeypatch.setattr(forms_repo, "described", lambda db, ids, organisation_id: (
        asked.append(organisation_id), described(db, list(ids), organisation_id))[1])
    assert len(call(desk, 8, "GET", "?scope=all", None, READ).json()["items"]) == 2
    assert asked == [ORG]


def test_the_log_does_not_say_who_took_it_or_had_it(log):  # noqa: F811
    task = begin(log, HOLDS_HR)
    begun(log, 6, task)
    assert reassign(log, task.id, 7).status_code == 200

    def told(items):
        taken = next(e for e in items if e["action"] == "workflow.task_claimed")
        given = next(e for e in items if e["action"] == "workflow.task_reassigned")
        return taken["actor_id"], given["actor_id"], given["data"].get("from_employee"), given["data"].get("to_employee")

    assert told(events(log)) == told(history(log)) == (6, 8, 6, 7)
    log.other.settings = {"anonymous": True}
    log.asked.clear()
    assert told(events(log)) == told(history(log)) == (None, 8, None, None)
    assert all(6 not in asked and 7 not in asked for asked in log.asked)
    [taken] = [e for e in events(log) if e["action"] == "workflow.task_claimed"]
    assert (taken["ip"], taken["correlation_id"]) == (None, None)
    log.form_gone = True
    assert told(events(log)) == (None, 8, None, None)


def test_what_the_log_looks_up_is_of_the_organisation():
    db = Recorder()
    assert audit_repo.form_tasks(db, {5}, organisation_id=ORG) == audit_repo.runs(db, {1}, organisation_id=ORG) == []
    assert forms_repo.described(db, [8], ORG) == {}
    assert "workflow_tasks.organisation_id = 10 AND workflow_instances.organisation_id = 10" in db.sql[0]
    assert "workflow_instances.organisation_id = 10" in db.sql[1] and "forms.organisation_id = 10" in db.sql[2]


def test_nor_when_asked_for_by_name(log):  # noqa: F811
    task = begin(log, HOLDS_HR)
    begun(log, 6, task)
    assert [e["action"] for e in events(log, "?actor_id=6") if e["entity_type"] == "workflow_instance"] == []


# --- L2: the name on it is hidden for the first response's sake ---


@pytest.fixture
def filled(log):  # noqa: F811
    """The sender's manager has filled in a form, and then the sender's form
    was made anonymous. The run waits."""
    task = begin(log, MANAGER, then=(node("w", "wait", duration={"amount": 5, "unit": "days"}),))
    log.later(minutes=7)
    send(log, begun(log, 3, task))
    log.run()
    log.before = events(log)
    make_anonymous(log)
    log.task = tasks(log)[0]
    return log


def test_a_hidden_name_has_no_times_and_no_form(filled):
    page, listed, entry = seen(filled, 8, filled.task, READ)
    assert len(listed) == 1
    for shown in (page, *listed, entry):
        assert shown["assignee"] is None and [shown[t] for t in TIMES] == [None] * 4
    assert (page["form_step"], entry["decided_by"]) == (None, None)
    page, _, entry = seen(filled, 3, filled.task, READ)  # their own
    assert page["form_step"]["form_id"] == 8 and page["decided_at"] and entry["decided_at"]


def test_the_log_leaves_out_that_it_was_answered(filled):
    assert "workflow.task_answered" in {e["action"] for e in filled.before}
    for page in (events(filled), history(filled)):
        assert page and "workflow.task_answered" not in {e["action"] for e in page}
        # nor does the step after it say when
        assert {e["occurred_at"][11:19] for e in page if e["entity_type"] == "workflow_instance"} == {"00:00:00"}


def test_the_log_of_one_the_workflow_never_knew_keeps_its_times(log):  # noqa: F811
    log.submission.user_id, log.submission.respondent_key = None, "k"
    log.submission.employee = None
    with log.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE submissions SET user_id = NULL, respondent_key = 'k'")
    make_anonymous(log)
    begin(log)
    assert log.instance.requester_id is None
    assert {e["occurred_at"][11:19] for e in history(log)} != {"00:00:00"}


def test_only_the_day_of_a_task_that_others_have(desk):  # noqa: F811
    """It opened the moment the form before it was filled in."""
    doc = document(
        node("fill", "form", form_id=8, assignee=MANAGER), node("ask", "task", assignees=[someone(4)], deadline={
            "amount": 1, "unit": "days", "clock": "calendar"}), node("d", "end"),
        links=[("t", "next", "fill"), ("fill", "next", "ask"), ("ask", "next", "d")],
    )
    [fill] = start(desk, doc)
    send(desk, begun(desk, 3, fill))
    desk.run()
    asked = tasks(desk)[-1]
    make_anonymous(desk)
    page, _, entry = seen(desk, 8, asked, READ)
    for shown in (page, entry):
        assert shown["assignee"]["id"] == 4 and {shown["opened_at"][11:19], shown["due_at"][11:19]} == {"00:00:00"}
    assert seen(desk, 4, asked)[0]["opened_at"][11:19] != "00:00:00"


# --- L3: when a wait is over ---


@pytest.mark.parametrize("config, told", [
    ({"duration": {"amount": 5, "unit": "days"}}, True), ({"until": "2027-01-01"}, True),
    ({"until": {"var": "q.why"}}, False),
])
def test_a_date_from_the_answers_is_not_told(runs, config, told):  # noqa: F811
    runs.submission.answers["2"] = "2027-01-01"
    start(runs, straight(node("w", "wait", **config)))
    assert runs.instance.wake_at is not None
    for one in (ok(ask(runs, "GET", "/1", 3, READ)), *ok(ask(runs, "GET", "", 3, READ))["items"]):
        assert (one["wake_at"] is not None) is told


def test_nor_does_the_log_say_so(runs, log):  # noqa: F811
    start(runs, straight(node("w", "wait", until={"var": "q.why"})))
    ok(ask(runs, "POST", "/1/retry"))
    actions = ("workflow.instance_failed", "workflow.instance_retried")
    for page in (events(runs), history(runs)):
        assert {e["action"]: e["data"]["error"] for e in page if e["action"] in actions} == dict.fromkeys(
            actions, "rule_failed")
        assert "wait_date" not in str(page)
    assert {e.data["error"] for e in runs.log() if e.action in actions} == {"wait_date_invalid"}  # as it was


def test_that_an_answer_was_no_date_is_not_told(runs):  # noqa: F811
    start(runs, straight(node("w", "wait", until={"var": "q.why"})))
    assert runs.instance.error == "wait_date_invalid"
    one = ok(ask(runs, "GET", "/1", 3, READ))
    assert one["error"] == "rule_failed" and "date" not in one["error_message"]
    assert [n.params["run_error"] for n in runs.told] == ["rule_failed"]


# --- L4: a condition on another response ---


def by_form(world):  # noqa: F811
    """The form, a condition on its answer, and then an approval by 4."""
    world.publish(document(
        node("fill", "form", form_id=8, assignee=someone(3)),
        node("q", "condition", branches=[{"id": "long", "when": {">": [{"var": "q.days"}, 3]}}]),
        node("c", "condition", branches=[
            {"id": "x", "when": {"==": [{"var": "q.days"}, 99]}},
            {"id": "b", "when": {"==": [{"var": "forms.fill.cover"}, COVER]}},
        ]),
        approval(someone(4)), node("ok", "end", outcome=A), node("no", "end", outcome=R),
        links=[("t", "next", "fill"), ("fill", "next", "q"), ("q", "long", "c"), ("q", "default", "no"),
               ("c", "b", "ask"), ("c", "x", "no"), ("c", "default", "no"), ("ask", "approved", "ok"),
               ("ask", "rejected", "no")],
    ))
    world.event()
    world.run()
    send(world, begun(world, 3, tasks(world)[0]))
    world.run()
    return tasks(world)[1]


def went(items):
    """Which way each condition went, by its node."""
    return {e["data"]["node"]: e["data"].get("port") for e in items if (e["data"] or {}).get("node_type") == "condition"}


def test_a_condition_on_a_form_step_is_not_told(log):  # noqa: F811
    task = by_form(log)
    page = call(log, 4, "GET", f"/{task.id}")
    assert [c["node_id"] for c in page.json()["why"]["conditions"]] == ["q"] and COVER not in page.text
    for items in (events(log), history(log)):  # also to who reviews the first response
        assert went(items) == {"q": "long", "c": None}
        assert COVER not in str(items)


def test_nor_one_on_what_another_workflow_gave(runs, log):  # noqa: F811
    condition = node("c", "condition", branches=[{"id": "b", "when": {">": [{"var": "fields.days"}, 3]}}])
    doc = lambda **trigger: document(  # noqa: E731
        condition, approval(someone(4)), node("ok", "end", outcome=A), node("no", "end", outcome=R),
        links=[("t", "next", "c"), ("c", "b", "ask"), ("c", "default", "no"), ("ask", "approved", "ok"),
               ("ask", "rejected", "no")], **trigger,
    )
    runs.publish(doc(**BELOW), id=2)
    runs.publish(calls(days={"var": "q.days"}))
    runs.event()
    runs.run()
    runs.run()
    [task] = tasks(runs)
    assert call(runs, 4, "GET", f"/{task.id}").json()["why"]["conditions"] == []
    assert went(events(runs)) == {"c": None}
    # its own fields come from the response it is about
    runs.publish(doc(), id=3)
    runs.event(id=79)
    runs.run()
    assert [c["node_id"] for c in call(runs, 4, "GET", f"/{tasks(runs)[-1].id}").json()["why"]["conditions"]] == ["c"]


@pytest.mark.parametrize("params, told", [
    ({"title": {"var": "fields.cover"}, "body": "x"}, [7]), ({"title": "x", "body": {"var": "q.days"}}, [6, 7]),
])
@pytest.mark.parametrize("anonymous_now", [False, True])
def test_a_message_far_below_misses_who_the_form_was_about(desk, params, told, anonymous_now):  # noqa: F811
    """1 asks for the form and starts 2, which starts 3 with what it was given."""
    fields = {**BELOW, "fields": {}}
    desk.publish(document(tell({"kind": "role", "role_id": HR, "unit_id": 40}, params=params), node("d", "end"),
                          links=[("t", "next", "tell"), ("tell", "next", "d")], **fields), id=3)
    desk.publish(document(node("sub", "sub_workflow", workflow_id=3, inputs={"cover": {"var": "fields.given"}}),
                          node("d", "end"), links=[("t", "next", "sub"), ("sub", "next", "d")], **fields), id=2)
    desk.publish(document(
        node("fill", "form", form_id=8, assignee=someone(3)),
        node("sub", "sub_workflow", workflow_id=2, inputs={"given": {"var": "forms.fill.cover"}}), node("d", "end"),
        links=[("t", "next", "fill"), ("fill", "next", "sub"), ("sub", "next", "d")],
    ))
    desk.event()
    desk.run()
    send(desk, begun(desk, 3, tasks(desk)[0]))
    desk.submissions[800].subject_employee_id = 6
    before = len(desk.told)
    desk.run()
    if anonymous_now:
        desk.other.settings = {"anonymous": True}
    for _ in range(3):
        desk.run()
    assert [n.recipient_id for n in desk.told[before:]] == told


def test_what_a_condition_reads():
    def reads(path, **kwargs):
        rule = {"==": [{"var": path}, 1]}
        return context.reads_other_answers({"config": {"branches": [{"when": True}, {"when": rule}]}}, **kwargs)

    assert reads("forms.a.b", child=False) and reads("fields.a", child=True)
    assert not reads("fields.a", child=False) and not reads("q.a", child=True)
    assert reads({"cat": ["forms", ".a.b"]}, child=False)  # nobody can say what it reads


# --- L5 and L6: where a run got to ---


@pytest.fixture
def masked(runs):  # noqa: F811
    """A run that asks the sender's manager, whose sender must not be known."""
    start(runs, asks({**approval(), "name": "Boss approves"}, ))
    runs.later(minutes=3)
    make_anonymous(runs)
    return runs


def test_where_it_stands_is_not_told(masked):
    one = ok(ask(masked, "GET", "/1"))
    assert one["step"] == {"node_id": "", "title": "", "type": None}
    assert (one["open_tasks"], one["children"], one["wake_at"], one["steps_done"]) == (0, [], None, 0)
    assert one["updated_at"][11:19] == "00:00:00" and one["can_cancel"] is True
    [listed] = ok(ask(masked, "GET"))["items"]
    assert listed["step"] == one["step"] and "Boss" not in str(listed) and listed["updated_at"][11:19] == "00:00:00"


def test_nor_which_others_it_started(runs):  # noqa: F811
    runs.publish(asks(approval(someone(3)), **BELOW), id=2)
    runs.publish(calls())
    runs.event()
    runs.run()
    runs.run()
    assert len(ok(ask(runs, "GET", "/1"))["children"]) == 1
    make_anonymous(runs)
    assert ok(ask(runs, "GET", "/1"))["children"] == []
    assert ok(ask(runs, "GET", "/2"))["started_at"][11:19] == "00:00:00"


def test_one_that_another_started_is_not_in_the_list(runs):  # noqa: F811
    runs.publish(asks(approval(someone(3)), **BELOW), id=2)
    runs.publish(calls())
    runs.event()
    runs.run()
    runs.run()

    def listed(query=""):
        page = ok(ask(runs, "GET", query))
        assert page["total"] == len(page["items"])
        return sorted(r["id"] for r in page["items"])

    assert listed() == [1, 2]
    make_anonymous(runs)
    assert listed() == [1] and listed("?workflow_id=2") == []
    runs.change(2, status="failed", error="step_error")
    assert listed() == [1, 2] == sorted([*listed("?status=waiting"), *listed("?status=failed")])
    runs.change(2, status="waiting", requester_id=None)  # it never knew the sender
    assert listed() == [1, 2]


def test_nor_among_the_stuck_ones_when_it_is_late(runs):  # noqa: F811
    runs.publish(asks(approval(someone(3)), **BELOW), id=2)
    runs.publish(calls())
    runs.event()
    runs.run()
    runs.run()
    runs.change(2, status="running", available_at=runs.now - timedelta(minutes=16))
    assert stuck(runs) == [(2, "late")]
    make_anonymous(runs)
    assert stuck(runs) == []
    runs.change(2, status="failed", error="step_error")
    assert stuck(runs) == [(2, "failed")]


def test_nor_that_its_people_are_gone(masked):
    with masked.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE employees SET is_active = 0 WHERE id = 3")
    assert stuck(masked) == []
    with masked.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE forms SET settings = '{}'")
    assert stuck(masked) == [(1, "nobody")]
    # it stopped: that is told, without where
    make_anonymous(masked)
    masked.change(status="failed", error="step_error")
    assert stuck(masked) == [(1, "failed")]


def test_one_whose_sender_it_never_knew_is_told(masked):
    masked.change(requester_id=None)
    one = ok(ask(masked, "GET", "/1"))
    assert (one["step"]["title"], one["open_tasks"], one["steps_done"]) == ("Boss approves", 1, 1)
    with masked.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE employees SET is_active = 0 WHERE id = 3")
    assert stuck(masked) == [(1, "nobody")]


def test_a_task_has_the_workflow_s_name_for_a_title(masked):
    [task] = tasks(masked)
    page, listed, entry = seen(masked, 8, task, READ)
    assert len(listed) == 1 and {s["title"] for s in (page, *listed, entry)} == {"W1"}
    page, _, entry = seen(masked, 3, task, READ)  # whose it is
    assert (page["title"], entry["title"]) == ("Boss approves",) * 2


def test_nor_its_instructions(runs):  # noqa: F811
    doc = document(node("ask", "task", assignees=[MANAGER], instructions="As their manager"), node("d", "end"),
                   links=[("t", "next", "ask"), ("ask", "next", "d")])
    [task] = start(runs, doc)
    make_anonymous(runs)
    assert seen(runs, 8, task, READ)[0]["instructions"] == ""
    assert seen(runs, 3, task)[0]["instructions"] == "As their manager"


def test_the_alert_does_not_say_the_step(runs):  # noqa: F811
    assert stopped(runs).status == "failed" and runs.told[-1].params["step"] == "Manager"
    runs.publish(asks({**approval(someone(5)), "name": "Boss approves"}), id=2)
    for id in (501, 502):
        runs.respond(id)
        runs.event(submission=id, id=id)
    make_anonymous(runs)
    runs.run()
    params = runs.told[-1].params
    assert (params["workflow"], params["step"]) == ("W2", "W2") and "node_id" not in params and "Boss" not in str(params)
    # once an hour holds for these too: two runs of W2 stopped, and one of them was told
    assert [n.params["workflow"] for n in runs.told].count("W2") == 1
