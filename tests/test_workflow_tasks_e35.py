"""E3.5: who is asked and how their decisions add up (workflows/approvals.py),
and the task API (modules/workflow_tasks), over HTTP on the SQLite of
workflow_world.py: the engine, the queries of the inbox and the requests run
for real."""

import ast
import itertools
import pathlib
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

import db as database
import main
from common import i18n
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.employees import repository as employees_repo
from modules.employees.model import Employee
from modules.retention import repository as retention_repo
from modules.roles import repository as roles_repo
from modules.workflow_tasks import repository, service
from modules.workflow_tasks.model import WorkflowTask
from modules.workflows import approvals, engine
from modules.workflows.approvals import settle
from modules.workflows.model import WorkflowInstance
from tests.conftest import REAL_HAS_APPROVAL, employee_token
from tests.test_rls import render
from tests.workflow_world import (
    ORG, OTHER, SECRET, document, node, tell, world,  # noqa: F401  (a fixture)
)

HR = 8  # a role that 6 and 7 hold in unit 40, and 8 in unit 50
WORDS = "Kilimanjaro"  # a comment: never in the audit log
KEY = "key-00000001"

A, R, N = "approved", "rejected", None


# --- how decisions add up ---


@pytest.mark.parametrize("mode, given, expected", [
    ("any", [N, N], N), ("any", [N, A], A), ("any", [R, N], R), ("any", [], N),
    ("all", [A, N, N], N), ("all", [A, A, N], N), ("all", [A, A, A], A), ("all", [A, R, N], R), ("all", [A], A),
    ("all", [], N),
    ("sequential", [A, N], N), ("sequential", [A, A], A), ("sequential", [R, N], R),
    ("majority", [A], A), ("majority", [R], R),
    ("majority", [A, N], N), ("majority", [A, A], A), ("majority", [A, R], R), ("majority", [R, N], R),
    ("majority", [A, A, N], A), ("majority", [A, R, N], N), ("majority", [R, R, N], R), ("majority", [A, R, A], A),
    ("majority", [A, A, N, N], N), ("majority", [A, A, R, N], N), ("majority", [A, A, R, R], R),
    ("majority", [A, A, A, N], A), ("majority", [R, R, N, N], R),
])
def test_what_the_decisions_come_to(mode, given, expected):
    assert settle(mode, given) == expected


def test_a_settled_vote_never_turns_by_later_ones():
    for size in range(1, 6):
        for votes in itertools.product((A, R), repeat=size):
            for mode in ("all", "majority"):
                said = [settle(mode, [*votes[:n], *[N] * (size - n)]) for n in range(size + 1)]
                settled = [s for s in said if s]
                assert settled and len(set(settled)) == 1, (mode, votes)
                assert said == [N] * (len(said) - len(settled)) + settled


# --- the world, with an API on it ---


def person(world, id, *, unit=40, role=5, **more):
    world.people[id] = Employee(id=id, organisation_id=ORG, unit_id=unit, role_id=role, is_active=True, **more)


@pytest.fixture
def office(world, monkeypatch):
    person(world, 6, role=HR)
    person(world, 7, role=HR)
    person(world, 8, role=HR, unit=50)
    with world.engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE forms (id INTEGER, name TEXT, type TEXT, settings TEXT, "
                                    "created_by INTEGER, organisation_id INTEGER DEFAULT 10)")
        connection.exec_driver_sql("CREATE TABLE submissions (id INTEGER, form_id INTEGER, organisation_id INTEGER, "
                                    "subject_employee_id INTEGER, user_id INTEGER)")
        connection.exec_driver_sql("INSERT INTO forms VALUES (7, 'Leave', 'questionnaire', '{}', 9, 10)")
        connection.exec_driver_sql("INSERT INTO submissions VALUES (500, 7, 10, NULL, 2), (501, 7, 10, NULL, 2)")
    monkeypatch.setattr(
        employees_repo, "get_employees_in_organisation",
        lambda db, ids, organisation_id: [
            SimpleNamespace(id=i, first_name=f"P{i}", last_name="") for i in ids
            if i in world.people and world.people[i].organisation_id == organisation_id
        ],
    )
    monkeypatch.setattr(
        employees_repo, "names_in_organisation",
        lambda db, ids, organisation_id, *, unit_ids=None: {
            i: f"P{i}" for i in ids if i in world.people and world.people[i].organisation_id == organisation_id
            and (unit_ids is None or world.people[i].unit_id in unit_ids)
        },
    )
    monkeypatch.setattr(
        roles_repo, "get_role",
        lambda db, role_id, organisation_id: SimpleNamespace(name="HR") if organisation_id == ORG else None,
    )
    monkeypatch.setattr(approvals, "_now", lambda: world.now)
    monkeypatch.setattr(repository, "has_approval", REAL_HAS_APPROVAL)
    monkeypatch.setattr(service, "_now", lambda: world.now)
    monkeypatch.setattr("modules.results.service.replace_values", lambda *a, **kw: None)

    def session():
        with database.SessionLocal() as db:
            yield db

    from fastapi.testclient import TestClient
    main.app.dependency_overrides[get_db] = session
    world.client = TestClient(main.app)
    yield world
    main.app.dependency_overrides.clear()


def signed(world, id, *permissions):
    p = world.people[id]
    return employee_token(
        id=id, organisation_id=p.organisation_id, role_id=p.role_id, unit_id=p.unit_id, permissions=permissions,
    )


def call(world, who, method, path="", body=None, *permissions):
    return world.client.request(
        method, f"/workflow-tasks{path}", json=body, headers=signed(world, who, *permissions),
    )


def decide(world, who, task, outcome=A, *, key=KEY, **more):
    return call(world, who, "POST", f"/{task}/decide", {"outcome": outcome, "decision_key": key, **more})


def refused(answer, status, code):
    assert (answer.status_code, answer.json().get("error")) == (status, f"workflow_tasks.{code}"), answer.text


def inbox(world, who, query="", *permissions):
    answer = call(world, who, "GET", query, None, *permissions)
    assert answer.status_code == 200, answer.text
    return [t["id"] for t in answer.json()["items"]]


def tasks(world):
    return world.rows(WorkflowTask)


def approval(*approvers, id="ask", **config):
    return node(id, "approval", approvers=list(approvers) or [{"kind": "manager"}], **config)


def asks(step, **trigger):
    """trigger -> the approval -> approved / rejected ends."""
    links = [("t", "next", "ask"), ("ask", "approved", "ok")]
    if step["config"].get("on_reject") != "return":
        links.append(("ask", "rejected", "no"))
    return document(
        step, node("ok", "end", outcome=A), node("no", "end", outcome=R), links=links, **trigger,
    )


def start(world, doc):
    world.publish(doc)
    world.event()
    world.run()
    return tasks(world)


def failure(world):
    [entry] = world.log("workflow.instance_failed")
    return entry.data


def someone(id):
    return {"kind": "employee", "employee_id": id}


HOLDS_HR = {"kind": "role", "role_id": HR}


# --- who is asked ---


@pytest.mark.parametrize("rule, expected, path", [
    ({"kind": "manager"}, 3, [3]), ({"kind": "manager", "levels": 2}, 4, [3, 4]), ({"kind": "unit_head"}, 3, []),
    (someone(4), 4, []),
])
def test_one_person_is_asked_and_the_trace_says_why(office, rule, expected, path):
    [task] = start(office, asks(approval(rule)))
    assert (task.assignee_id, task.kind, task.status, task.organisation_id) == (expected, "approval", "open", ORG)
    assert task.trace["kind"] == rule["kind"] and task.trace["path"] == path and task.trace["rule"] == 0
    one = office.instance
    assert (one.status, one.current_node_id, one.round) == ("waiting", "ask", task.round)


@pytest.mark.parametrize("rule, reason", [
    ({"kind": "manager", "levels": 3}, "no_manager"), (someone(5), "inactive"), (someone(90), "inactive"),
    ({"kind": "unit_head", "unit_id": 50}, "inactive"), ({"kind": "unit_head", "unit_id": 60}, "no_head"),
    ({"kind": "role", "role_id": 77}, "nobody_in_role"), ({"kind": "manager", "of": "subject"}, "person_unknown"),
    ({"kind": "unit_head", "of": "subject"}, "no_unit"), (someone(2), "own_request"),
])
def test_nobody_to_ask_fails_the_step_and_says_why(office, rule, reason):
    assert start(office, asks(approval(rule))) == []
    one = office.instance
    assert (one.status, one.error, one.error_node_id) == ("failed", "no_approver", "ask")
    assert failure(office)["missing"] == [{"rule": 0, "kind": rule["kind"], "reason": reason}]


def test_a_deactivated_manager_is_not_passed_over_for_theirs(office):
    office.people[3].is_active = False
    start(office, asks(approval()))
    assert failure(office)["missing"][0]["reason"] == "inactive"


def test_an_anonymous_response_has_no_requester_to_go_by(office):
    office.submission.user_id = office.submission.employee = None
    start(office, asks(approval()))
    assert failure(office)["missing"][0]["reason"] == "person_unknown"


def test_any_passes_over_a_rule_that_finds_nobody_the_other_modes_do_not(office):
    rules = [someone(5), someone(4)]
    [task] = start(office, asks(approval(*rules)))
    assert task.assignee_id == 4
    assert office.log("workflow.step")[0].data["missing"] == [{"rule": 0, "kind": "employee", "reason": "inactive"}]


@pytest.mark.parametrize("mode", ["all", "majority", "sequential"])
def test_an_approval_that_was_asked_for_is_never_left_out(office, mode):
    assert start(office, asks(approval(someone(5), someone(4), mode=mode))) == []
    assert office.instance.error == "no_approver"


def test_the_requester_is_left_out_of_their_own_role(office):
    office.people[2].role_id = HR
    votes = start(office, asks(approval(HOLDS_HR, mode="all")))
    assert [t.assignee_id for t in votes] == [6, 7]


def test_a_person_two_rules_mean_votes_once(office):
    votes = start(office, asks(approval({"kind": "manager"}, {"kind": "unit_head"}, someone(4), mode="all")))
    assert [t.assignee_id for t in votes] == [3, 4]


def test_too_many_to_ask_is_a_mistake(office):
    for i in range(1000, 1101):
        person(office, i, role=55)
    assert start(office, asks(approval({"kind": "role", "role_id": 55}, mode="all"))) == []
    assert office.instance.error == "too_many_people"


# --- the modes, end to end ---


@pytest.mark.parametrize("mode, votes, outcome", [
    ("any", {3: A}, A), ("any", {4: R}, R),
    ("all", {3: A, 4: A, 6: A}, A), ("all", {3: A, 4: R}, R),
    ("majority", {3: A, 6: A}, A), ("majority", {3: R, 4: R}, R), ("majority", {3: R, 4: A, 6: A}, A),
    ("sequential", {3: A, 4: A, 6: A}, A), ("sequential", {3: A, 4: R}, R),
])
def test_each_mode_to_its_end(office, mode, votes, outcome):
    start(office, asks(approval(someone(3), someone(4), someone(6), mode=mode)))
    for i, (who, vote) in enumerate(votes.items()):
        assert office.instance.status == "waiting"
        [mine] = inbox(office, who)
        assert decide(office, who, mine, vote).status_code == 200
        if mode == "sequential":
            office.later(minutes=1)
            office.run()
    office.later(minutes=1)
    office.run()
    one = office.instance
    assert (one.status, one.outcome, one.round) == ("completed", outcome, None)
    assert one.decisions["ask"]["outcome"] == outcome and one.decisions["ask"]["by"] in votes
    assert one.decisions["ask"]["at"].startswith("20")
    assert [t.status for t in tasks(office)].count("done") == len(votes)
    assert not [t for t in tasks(office) if t.status in ("open", "pending")]
    # nobody has anything left
    assert [inbox(office, who) for who in (3, 4, 6)] == [[], [], []]


def test_in_turn_the_next_one_sees_it_only_when_it_is_theirs(office):
    first, second = start(office, asks(approval(someone(3), someone(4), mode="sequential")))
    assert (first.status, second.status, second.opened_at) == ("open", "pending", None)
    assert inbox(office, 4) == []
    refused(call(office, 4, "GET", f"/{second.id}"), 404, "not_found")
    refused(decide(office, 4, second.id), 404, "not_found")
    decide(office, 3, first.id)
    office.later(minutes=1)
    office.run()
    assert inbox(office, 4) == [second.id] and tasks(office)[1].opened_at is not None


def test_in_turn_one_deactivated_meanwhile_fails_the_step(office):
    first, _ = start(office, asks(approval(someone(3), someone(4), mode="sequential")))
    office.people[4].is_active = False
    decide(office, 3, first.id)
    office.later(minutes=1)
    office.run()
    assert office.instance.error == "no_approver" and failure(office)["missing"] == [{"rule": 1, "reason": "inactive"}]
    assert [t.status for t in tasks(office)] == ["done", "cancelled"]


def test_a_later_step_reads_the_decision(office):
    office.publish(document(
        approval(), node("c", "condition", branches=[{"id": "yes", "when": {"==": [{"var": "decisions.ask.by"}, 3]}}]),
        node("ok", "end", outcome=A), node("no", "end", outcome=R),
        links=[("t", "next", "ask"), ("ask", "approved", "c"), ("ask", "rejected", "no"), ("c", "yes", "ok"),
               ("c", "default", "no")],
    ))
    office.event()
    office.run()
    decide(office, 3, tasks(office)[0].id)
    office.later(minutes=1)
    office.run()
    assert office.instance.outcome == A


def test_a_loop_asks_again_in_a_round_of_its_own(office):
    office.publish(document(
        approval(), node("ok", "end", outcome=A),
        links=[("t", "next", "ask"), ("ask", "approved", "ok"), ("ask", "rejected", "ask", 1)],
    ))
    office.event()
    office.run()
    for turn in (1, 2):
        [mine] = inbox(office, 3)
        assert decide(office, 3, mine, R, key=f"key-turn-{turn}").status_code == 200
        office.later(minutes=1)
        office.run()
    assert len({t.round for t in tasks(office)}) == 2
    assert office.instance.error == "max_passes"


# --- a task ---


def test_a_task_is_done_by_whoever_does_it_first(office):
    office.publish(document(
        node("todo", "task", assignees=[{"kind": "requester"}, HOLDS_HR], instructions="Update the roster"),
        node("ok", "end"), links=[("t", "next", "todo"), ("todo", "next", "ok")],
    ))
    office.event()
    office.run()
    own, pool = tasks(office)
    assert inbox(office, 2) == [own.id] and inbox(office, 7) == [pool.id]
    refused(decide(office, 7, pool.id, A), 422, "wrong_outcome")
    read = decide(office, 7, pool.id, "done").json()
    assert (read["outcome"], read["instructions"], read["mode"]) == ("done", "Update the roster", None)
    refused(decide(office, 2, own.id, "done"), 409, "closed")
    office.later(minutes=1)
    office.run()
    assert office.instance.status == "completed" and office.instance.decisions["todo"]["by"] == 7


# --- claiming ---


def test_a_role_shares_one_task_until_someone_takes_it(office):
    [task] = start(office, asks(approval(HOLDS_HR)))
    assert (task.assignee_id, task.role_id, task.unit_id) == (None, HR, 40)
    assert inbox(office, 6) == inbox(office, 7) == [task.id]
    assert inbox(office, 8) == inbox(office, 3) == []  # the role in another unit, another role
    refused(call(office, 8, "POST", f"/{task.id}/claim"), 404, "not_found")
    said = len(office.announced)
    read = call(office, 6, "POST", f"/{task.id}/claim").json()
    assert len(office.announced) == said + 1  # a chart of whose tasks are open (T4.7.6)
    assert read["assignee"]["id"] == 6 and not read["can_claim"] and read["can_decide"]
    assert call(office, 6, "POST", f"/{task.id}/claim").status_code == 200
    assert len(office.log("workflow.task_claimed")) == 1
    assert inbox(office, 7) == []
    refused(call(office, 7, "POST", f"/{task.id}/claim"), 409, "already_claimed")
    refused(decide(office, 7, task.id), 409, "already_claimed")
    refused(call(office, 7, "GET", f"/{task.id}"), 404, "not_found")
    assert decide(office, 6, task.id).status_code == 200


def test_a_role_can_decide_without_claiming_but_not_their_own_request(office):
    office.people[2].role_id = HR
    [task] = start(office, asks(approval(HOLDS_HR)))
    assert inbox(office, 2) == []
    for answer in (call(office, 2, "GET", f"/{task.id}"), decide(office, 2, task.id)):
        refused(answer, 404, "not_found")
    assert decide(office, 7, task.id).status_code == 200
    assert tasks(office)[0].decided_by == tasks(office)[0].assignee_id == 7


def test_the_sender_of_an_anonymous_response_cannot_approve_it(office):
    from modules.submissions import service as submissions_service
    me = EmployeePrincipal(id=6, jti="", organisation_id=ORG)
    office.submission.user_id = office.submission.employee = None
    office.submission.respondent_key = submissions_service._anonymous_key(office.form.id, me)
    [task] = start(office, asks(approval({**HOLDS_HR, "unit_id": 40})))
    assert office.instance.requester_id is None
    refused(call(office, 6, "POST", f"/{task.id}/claim"), 403, "own_request")
    refused(decide(office, 6, task.id), 403, "own_request")
    read = decide(office, 7, task.id).json()
    assert read["requester"] is None


# --- deciding ---


def test_the_same_decision_twice_is_saved_once(office):
    [task] = start(office, asks(approval()))
    first = decide(office, 3, task.id, A, comment=WORDS)
    again = decide(office, 3, task.id, A, comment=WORDS)
    assert first.status_code == again.status_code == 200
    assert first.json()["decided_at"][:19] == again.json()["decided_at"][:19]
    assert len(office.log("workflow.task_decided")) == 1
    refused(decide(office, 3, task.id, R), 409, "key_reused")
    refused(decide(office, 3, task.id, A, key="another-key"), 409, "already_decided")
    # and still after the workflow has gone on
    office.later(minutes=1)
    office.run()
    assert decide(office, 3, task.id, A).status_code == 200
    assert office.instance.status == "completed" and office.instance.decisions["ask"]["comment"] == WORDS


def test_a_rejection_may_need_a_comment(office):
    [task] = start(office, asks(approval(comment_required_on_reject=True)))
    refused(decide(office, 3, task.id, R), 422, "comment_required")
    refused(decide(office, 3, task.id, R, comment="   "), 422, "comment_required")
    assert tasks(office)[0].status == "open" and office.instance.status == "waiting"
    assert decide(office, 3, task.id, R, comment=WORDS).status_code == 200


@pytest.mark.parametrize("body", [
    {"outcome": A}, {"outcome": A, "decision_key": "short"}, {"outcome": "resubmitted", "decision_key": KEY},
    {"outcome": A, "decision_key": KEY, "by": 4}, {"outcome": A, "decision_key": KEY, "comment": "x" * 2001},
    {"outcome": A, "decision_key": KEY, "comment": "a\u0000b"},
])
def test_a_bad_decision_is_refused(office, body):
    [task] = start(office, asks(approval()))
    assert call(office, 3, "POST", f"/{task.id}/decide", body).status_code == 422
    assert tasks(office)[0].status == "open"


def test_the_log_has_who_and_what_but_never_the_comment(office):
    [task] = start(office, asks(approval()))
    decide(office, 3, task.id, R, comment=WORDS)
    office.later(minutes=1)
    office.run()
    [entry] = office.log("workflow.task_decided")
    assert (entry.actor_id, entry.data["outcome"], entry.data["task_id"], entry.data["source"]) == (3, R, task.id, "api")
    assert WORDS not in str([r.data for r in office.log()]) and SECRET not in str([r.data for r in office.log()])


# --- what they see ---


def test_the_task_shows_the_response_and_why_it_is_theirs(office):
    office.publish(document(
        node("c", "condition", branches=[{"id": "long", "label": "Over 3 days", "when": {">": [{"var": "fields.days"}, 3]}}]),
        approval({"kind": "manager", "levels": 2}), node("ok", "end", outcome=A), node("no", "end", outcome=R),
        links=[("t", "next", "c"), ("c", "long", "ask"), ("c", "default", "ok"), ("ask", "approved", "ok"),
               ("ask", "rejected", "no")],
    ))
    office.event()
    office.run()
    [task] = tasks(office)
    read = call(office, 4, "GET", f"/{task.id}").json()
    assert [(a["key"], a["answer"]) for a in read["request"]["answers"]] == [("days", "5"), ("why", SECRET)]
    assert "right_answer" not in str(read)
    assert (read["workflow_name"], read["form_name"], read["requester"]) == (
        "W1", office.form.name, {"id": 2, "name": "P2"})
    why = read["why"]
    assert (why["rule"], why["levels"], [p["id"] for p in why["path"]]) == ("manager", 2, [3, 4])
    assert [(c["node_id"], c["branch"]) for c in why["conditions"]] == [("c", "Over 3 days")]
    assert why["conditions"][0]["when"] == {">": [{"var": "fields.days"}, 3]}
    # the branch tells of the answers: not for who only looks after the workflows
    answer = call(office, 8, "GET", f"/{task.id}", None, "workflows:read")
    assert answer.json()["why"]["conditions"] == [] and "Over 3 days" not in answer.text


def test_when_an_anonymous_response_was_sent_is_not_told(office):
    [task] = start(office, asks(approval(someone(3))))
    sent = office.submissions[500]
    sent.submitted_at = sent.edited_at = datetime(2026, 12, 24, 9, 41, 7, tzinfo=timezone.utc)
    request = call(office, 3, "GET", f"/{task.id}").json()["request"]
    assert "09:41:07" in request["submitted_at"] and "09:41:07" in request["edited_at"]
    make_anonymous(office)
    request = call(office, 3, "GET", f"/{task.id}").json()["request"]
    assert (request["submitted_at"], request["edited_at"]) == (None, None) and request["answers"]


@pytest.mark.parametrize("step, expected", [
    (approval(on_reject="return"), True), (approval(on_reject="route"), False), (approval(), False),
    # not a setting of a task: a document can't hold it, and it would mean nothing
    (node("ask", "task", assignees=[{"kind": "manager"}]), False),
])
def test_a_task_says_whether_a_rejection_goes_back_to_the_sender(office, step, expected):
    if step["type"] == "task":
        doc = document(step, node("ok", "end"), links=[("t", "next", "ask"), ("ask", "next", "ok")])
    else:
        doc = asks(step)
    [task] = start(office, doc)
    read = call(office, 3, "GET", f"/{task.id}").json()
    assert (read["kind"], read["returns_on_reject"]) == (step["type"], expected)
    # nothing else of the step's settings
    assert not {"config", "on_reject", "approvers", "assignees"} & set(read)


def test_a_returned_response_does_not_itself_return(office):
    task = returned(office)
    read = call(office, 2, "GET", f"/{task.id}").json()
    assert (read["kind"], read["returns_on_reject"]) == ("revision", False)


def test_who_looks_after_workflows_sees_the_task_but_not_the_words(office):
    [task] = start(office, asks(approval()))
    decide(office, 3, task.id, R, comment=WORDS)
    refused(call(office, 8, "GET", f"/{task.id}"), 404, "not_found")
    refused(call(office, 8, "GET", f"/{task.id}/history"), 404, "not_found")
    for path in (f"/{task.id}", f"/{task.id}/history", "?scope=all&status=done"):
        answer = call(office, 8, "GET", path, None, "workflows:read")
        assert answer.status_code == 200 and WORDS not in answer.text and SECRET not in answer.text
    assert call(office, 8, "GET", "?scope=all").status_code == 403
    [entry] = call(office, 3, "GET", f"/{task.id}/history").json()
    assert (entry["comment"], entry["outcome"], entry["decided_by"]["id"]) == (WORDS, R, 3)
    assert inbox(office, 3, "?status=done") == [task.id]


def test_a_form_made_anonymous_since_hides_who_sent_it(office):
    [task] = start(office, asks(approval()))
    office.form.settings = {"anonymous": True}
    with office.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE forms SET settings = '{\"anonymous\": true}'")
    assert call(office, 3, "GET", f"/{task.id}").json()["requester"] is None
    assert call(office, 3, "GET").json()["items"][0]["requester"] is None


# --- returned to the requester ---


def returned(world, *more_rules, **config):
    step = approval({"kind": "manager"}, *more_rules, on_reject="return", **config)
    [task, *_] = start(world, asks(step))
    assert decide(world, 3, task.id, R, comment=WORDS).status_code == 200
    world.later(minutes=1)
    world.run()
    return tasks(world)[-1]


def test_a_rejected_response_comes_back_changed_into_the_same_instance(office):
    task = returned(office)
    assert (task.kind, task.assignee_id, task.status) == ("revision", 2, "open")
    assert office.instance.status == "waiting" and inbox(office, 2) == [task.id]
    read = call(office, 2, "GET", f"/{task.id}").json()
    assert read["can_resubmit"] and not read["can_decide"] and read["why"]["rule"] == "requester"
    history = call(office, 2, "GET", f"/{task.id}/history").json()
    assert [h["comment"] for h in history] == [WORDS, None]
    form = call(office, 2, "GET", f"/{task.id}/form")
    assert form.status_code == 200 and form.json()["answers"] == {"1": "5", "2": SECRET}

    # no edit window is set on this form, and it closed meanwhile
    office.form.is_active = False
    body = {"answers": {"1": "2", "2": "Shorter"}, "decision_key": KEY}
    for _ in range(2):
        assert call(office, 2, "POST", f"/{task.id}/resubmit", body).status_code == 200
    assert office.emitted.count("submission.edited") == 1 and office.submission.answers["1"] == "2"
    office.later(minutes=1)
    office.run()
    one = office.instance
    assert (one.id, one.status, one.decisions) == (1, "waiting", {})
    assert one.fields == {"days": 2, "why": "Shorter"}
    [mine] = inbox(office, 3)
    decide(office, 3, mine, A, key="second-time")
    office.later(minutes=1)
    office.run()
    assert office.instance.outcome == A and len(office.instances) == 1


def test_after_a_return_every_approval_is_asked_for_again(office):
    office.publish(document(
        approval(someone(3), id="first"), approval(someone(4), id="second", on_reject="return"),
        node("ok", "end", outcome=A), node("no", "end", outcome=R),
        links=[("t", "next", "first"), ("first", "approved", "second"), ("first", "rejected", "no"),
               ("second", "approved", "ok")],
    ))
    office.event()
    office.run()
    for who, vote in ((3, A), (4, R)):
        [mine] = inbox(office, who)
        decide(office, who, mine, vote)
        office.later(minutes=1)
        office.run()
    [mine] = inbox(office, 2)
    call(office, 2, "POST", f"/{mine}/resubmit", {"answers": {"1": "30"}, "decision_key": KEY})
    office.later(minutes=1)
    office.run()
    assert office.instance.current_node_id == "first" and office.instance.passes == {"e0": 1}
    assert len(inbox(office, 3)) == 1 and inbox(office, 4) == []


def test_only_its_sender_resubmits_and_only_through_resubmit(office):
    task = returned(office)
    body = {"answers": {"1": "2"}, "decision_key": KEY}
    refused(call(office, 3, "POST", f"/{task.id}/resubmit", body), 404, "not_found")
    refused(call(office, 3, "GET", f"/{task.id}/form"), 404, "not_found")
    refused(decide(office, 2, task.id, A), 422, "wrong_outcome")
    first = tasks(office)[0]
    refused(call(office, 3, "POST", f"/{first.id}/resubmit", body), 409, "not_returned")
    refused(call(office, 3, "GET", f"/{first.id}/form"), 409, "not_returned")


def test_bad_answers_are_refused_and_it_stays_returned(office):
    task = returned(office)
    answer = call(office, 2, "POST", f"/{task.id}/resubmit", {"answers": {"1": "many"}, "decision_key": KEY})
    assert answer.status_code in (400, 422), answer.text
    assert tasks(office)[-1].status == "open" and office.instance.status == "waiting"


def test_nobody_to_return_it_to_fails_the_step(office):
    office.people[2].is_active = False
    step = approval(on_reject="return")
    [task] = start(office, asks(step))
    decide(office, 3, task.id, R)
    office.later(minutes=1)
    office.run()
    assert office.instance.error == "requester_unavailable"


# --- found in review ---


def anonymise(world):
    with database.SystemSession() as db:
        retention_repo.clear_workflow_data(db, organisation_id=ORG, submission_ids=[500])
        db.commit()
    world.submission.anonymised_at = world.now


def make_anonymous(world):
    world.form.settings = {**(world.form.settings or {}), "anonymous": True}
    with world.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE forms SET settings = '{\"anonymous\": true}'")


def edit(world, days="30"):
    return world.client.post("/submissions/500/edit", json={"answers": {"1": days}}, headers=signed(world, 2))


def test_what_is_being_approved_or_was_cannot_be_edited(office, monkeypatch):
    monkeypatch.setattr("modules.forms.behaviour.editable_until", lambda form, submission: office.now)
    monkeypatch.setattr("modules.forms.behaviour.can_edit", lambda form, submission: True)
    monkeypatch.setattr("modules.submissions.repository.save", lambda db, row: row)
    assert edit(office, "5").status_code == 200  # no workflow has it yet
    [task] = start(office, asks(approval()))
    for _ in range(2):
        answer = edit(office)
        assert (answer.status_code, answer.json()["error"]) == (409, "submissions.in_approval")
        if task.status == "open":
            decide(office, 3, task.id)
            office.run()
    assert office.submission.answers["1"] == "5" and office.instance.outcome == A


def test_whose_turn_never_came_reads_nothing(office):
    first, second = start(office, asks(approval(someone(3), someone(4), mode="sequential")))
    decide(office, 3, first.id, R, comment=WORDS)
    assert tasks(office)[1].status == "cancelled"
    refused(call(office, 4, "GET", f"/{second.id}"), 404, "not_found")
    refused(call(office, 4, "GET", f"/{second.id}/history"), 404, "not_found")


def test_made_anonymous_since_nothing_names_the_sender(office):
    task = returned(office)
    make_anonymous(office)
    first = tasks(office)[0]
    for who, path, *permissions in (
        (8, f"/{task.id}", "workflows:read"), (8, "?scope=all", "workflows:read"),
        (3, f"/{first.id}/history"), (3, f"/{first.id}"),
    ):
        answer = call(office, who, "GET", path, None, *permissions)
        assert answer.status_code == 200 and "P2" not in answer.text, path
    assert call(office, 3, "GET", f"/{first.id}").json()["why"]["path"] == []


def test_made_anonymous_since_reassigning_does_not_say_who_sent_it(office):
    [task] = start(office, asks(approval()))
    make_anonymous(office)
    assert reassign(office, task.id, 2).status_code == 200
    # they still can't approve it, and aren't offered to
    assert not call(office, 2, "GET", f"/{task.id}").json()["can_decide"]
    refused(decide(office, 2, task.id), 403, "own_request")


def test_the_log_hides_who_resubmitted_an_anonymous_response(office):
    from modules.audit import access
    task = returned(office)
    call(office, 2, "POST", f"/{task.id}/resubmit", {"answers": {"1": "2"}, "decision_key": KEY})
    me = EmployeePrincipal(id=8, jti="", organisation_id=ORG, permissions=["workflows:read"])
    for anonymous in (False, True):
        with database.SessionLocal() as db:
            assert access.check(db, me, "workflow_instance", 1).anonymous is anonymous
        make_anonymous(office)


def test_a_returned_response_that_is_anonymised_stops_its_workflow(office):
    returned(office)
    anonymise(office)
    assert (office.instance.status, office.instance.error) == ("failed", "response_anonymised")
    assert tasks(office)[-1].status == "cancelled" and inbox(office, 2) == []


def test_after_retention_nobody_votes_twice_or_leaves_a_comment(office):
    first, second, _ = start(office, asks(approval(someone(3), someone(4), someone(6), mode="majority")))
    decide(office, 3, first.id)
    anonymise(office)
    refused(reassign(office, second.id, 3), 409, "not_reassignable")
    decide(office, 4, second.id, A, comment=WORDS)
    assert tasks(office)[1].comment is None
    office.run()
    assert office.instance.outcome == A


def test_sent_again_its_review_is_open_again(office):
    task = returned(office)
    office.submission.review_status = "approved"
    call(office, 2, "POST", f"/{task.id}/resubmit", {"answers": {"1": "2"}, "decision_key": KEY})
    office.run()
    assert office.submission.review_status == "in_review" and office.instance.status == "waiting"


# --- reassigning ---


def reassign(world, task, to, who=8, permissions=("workflows:publish",), units=(40, 50)):
    """`units`: those whose people the caller can pick."""
    p = world.people[who]
    headers = employee_token(
        id=who, organisation_id=p.organisation_id, role_id=p.role_id, unit_id=p.unit_id, permissions=permissions,
        assigned_unit_ids=units,
    )
    return world.client.post(f"/workflow-tasks/{task}/reassign", json={"employee_id": to}, headers=headers)


def test_an_admin_gives_a_task_to_someone_else(office):
    [task] = start(office, asks(approval()))
    assert reassign(office, task.id, 4, permissions=("workflows:read", "workflows:update")).status_code == 403
    read = reassign(office, task.id, 4)
    assert read.status_code == 200 and SECRET not in read.text  # they aren't asked themselves
    assert inbox(office, 3) == [] and inbox(office, 4) == [task.id]
    refused(decide(office, 3, task.id), 404, "not_found")
    [move] = call(office, 4, "GET", f"/{task.id}").json()["why"]["reassigned"]
    assert (move["from_employee"]["id"], move["to_employee"]["id"], move["by"]["id"]) == (3, 4, 8)
    [entry] = office.log("workflow.task_reassigned")
    assert (entry.actor_id, entry.data["from_employee"], entry.data["to_employee"]) == (8, 3, 4)
    assert reassign(office, task.id, 4).status_code == 200 and len(office.log("workflow.task_reassigned")) == 1
    assert decide(office, 4, task.id).status_code == 200
    refused(reassign(office, task.id, 6), 409, "not_reassignable")


def test_who_cannot_be_given_an_approval(office):
    first, _ = start(office, asks(approval(someone(3), someone(4), mode="all")))
    refused(reassign(office, first.id, 5), 422, "assignee_invalid")
    refused(reassign(office, first.id, 90), 422, "assignee_invalid")
    refused(reassign(office, first.id, 2), 422, "assignee_is_requester")
    refused(reassign(office, first.id, 4), 422, "already_asked")
    task = tasks(office)[0]
    assert task.assignee_id == 3 and "reassigned" not in task.trace


def test_a_role_s_task_given_to_one_person_is_no_longer_the_role_s(office):
    [task] = start(office, asks(approval(HOLDS_HR)))
    reassign(office, task.id, 4)
    assert inbox(office, 6) == [] and inbox(office, 4) == [task.id]
    refused(decide(office, 6, task.id), 404, "not_found")


def test_a_returned_response_cannot_be_given_to_another(office):
    refused(reassign(office, returned(office).id, 4), 409, "not_reassignable")


# --- isolation ---


@pytest.mark.parametrize("method, path, body", [
    ("GET", "", None), ("GET", "/history", None), ("GET", "/form", None), ("POST", "/claim", None),
    ("POST", "/answer", None),
    ("POST", "/decide", {"outcome": A, "decision_key": KEY}),
    ("POST", "/resubmit", {"answers": {}, "decision_key": KEY}), ("POST", "/reassign", {"employee_id": 90}),
    ("POST", "/pause", {}), ("POST", "/resume", {}),
])
def test_another_organisation_s_task_is_a_404(office, method, path, body):
    [task] = start(office, asks(approval()))
    everything = ("workflows:read", "workflows:update", "workflows:publish")
    refused(call(office, 90, method, f"/{task.id}{path}", body, *everything), 404, "not_found")
    assert office.client.request(method, f"/workflow-tasks/{task.id}{path}", json=body).status_code == 401
    assert tasks(office)[0].status == "open" and office.instance.status == "waiting"


def test_another_organisation_lists_none_of_it(office):
    office.people[90].role_id, office.people[90].unit_id = HR, 40  # as if ids were shared
    start(office, asks(approval(HOLDS_HR)))
    assert inbox(office, 90) == inbox(office, 90, "?scope=all", "workflows:read") == []
    assert office.client.get("/workflow-tasks").status_code == 401


def test_every_endpoint_is_in_the_isolation_test():
    paths = {(m, r.path) for r in main.app.routes if r.path.startswith("/workflow-tasks") for m in r.methods}
    assert len(paths) == 11  # the list, and the ten above


# --- the rest ---


def test_retention_takes_out_what_was_written_and_who_decided(office):
    first, second = start(office, asks(approval(someone(3), someone(4), mode="all")))
    decide(office, 3, first.id, A, comment=WORDS)
    with database.SystemSession() as db:
        retention_repo.clear_workflow_data(db, organisation_id=OTHER, submission_ids=[500])
        db.commit()
    assert tasks(office)[0].comment == WORDS
    with database.SystemSession() as db:
        retention_repo.clear_workflow_data(db, organisation_id=ORG, submission_ids=[500])
        db.commit()
    done, waiting = tasks(office)
    assert (done.comment, done.decided_by, done.assignee_id, done.trace, done.outcome) == (None, None, None, {}, A)
    assert (waiting.assignee_id, waiting.trace) == (4, {})
    assert call(office, 4, "GET", f"/{waiting.id}").json()["why"]["rule"] is None
    decide(office, 4, waiting.id)
    office.later(minutes=1)
    office.run()
    assert office.instance.outcome == A


def test_the_response_and_then_the_instance_are_held(office, monkeypatch):
    from modules.submissions import repository as subs_repo
    from modules.workflows import repository as workflows_repo
    [task] = start(office, asks(approval()))
    order = []
    monkeypatch.setattr(subs_repo, "lock_submission", lambda db, id: order.append(("submission", id)))
    real = workflows_repo.lock_instance
    monkeypatch.setattr(workflows_repo, "lock_instance", lambda *a: order.append(("instance", a[1])) or real(*a))
    decide(office, 3, task.id)
    assert order == [("submission", 500), ("instance", 1)]


def test_a_failed_step_asks_nobody_twice(office, monkeypatch):
    real, tries = engine.approvals.tasks_repository.add_tasks, []

    def flaky(db, made):
        real(db, made)
        tries.append(1)
        if len(tries) == 1:
            raise ConnectionError

    monkeypatch.setattr(engine.approvals.tasks_repository, "add_tasks", flaky)
    assert start(office, asks(approval())) == []
    office.later(hours=1)
    office.run()
    assert len(tasks(office)) == 1 and office.instance.status == "waiting"


def test_replaying_the_event_asks_nobody_again(office):
    """Gate G1: one response, one instance, one approval, whatever is replayed."""
    [task] = start(office, asks(approval()))
    office.event()
    office.event("submission.graded", id=78)
    office.run()
    assert len(office.instances) == len(tasks(office)) == 1
    decide(office, 3, task.id)
    office.later(minutes=1)
    office.run()
    office.event()
    office.later(minutes=1)
    office.run()
    assert office.instance.outcome == A and len(tasks(office)) == 1


def test_the_migration_makes_the_table_the_model_has():
    # the second adds the deadline's columns and index (E3.6), the third a form's answer (E4.1),
    # the fourth what a delegation and a pause need (E4.2)
    sql = "".join(render("upgrade", *step) for step in (
        ("2f3a4b5c6d7e", "3a4b5c6d7e8f"), ("3a4b5c6d7e8f", "4b5c6d7e8f9a"), ("7e8f9a0b1c2d", "8f9a0b1c2d3e"),
        ("8f9a0b1c2d3e", "9a0b1c2d3e4f"),
    ))
    for column in WorkflowTask.__table__.c:
        assert f"\n    {column.name} " in sql or f"ALTER TABLE workflow_tasks ADD COLUMN {column.name} " in sql
    for index in WorkflowTask.__table__.indexes:
        assert f"CREATE INDEX {index.name} ON workflow_tasks ({', '.join(c.name for c in index.columns)})" in sql
    assert "GRANT SELECT, INSERT, UPDATE ON public.workflow_tasks TO cx_app" in sql
    names = {c.name for c in WorkflowTask.__table__.constraints if c.name and c.name != "pk_workflow_tasks"}
    assert all(name in sql for name in names)
    assert {"route", "round"} <= set(WorkflowInstance.__table__.c.keys())


def test_every_message_is_used():
    text = pathlib.Path(service.__file__).read_text(encoding="utf-8")
    used = {n.value for n in ast.walk(ast.parse(text)) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    codes = {c for c in i18n.codes() if c.startswith("workflow_tasks.")}
    assert codes and codes == {u for u in used if u.startswith("workflow_tasks.")}


def test_the_inbox_query_on_postgres_keeps_to_the_organisation():
    seen = []

    class Asked:
        def execute(self, stmt):
            seen.append(stmt)
            return SimpleNamespace(all=lambda: [])

        def scalar(self, stmt):
            seen.append(stmt)
            return 0

    me = EmployeePrincipal(id=6, jti="", organisation_id=ORG, role_id=HR, unit_id=40)
    repository.list_tasks(Asked(), me, everyone=False, done=False, limit=5, offset=0, now=datetime(2027, 1, 1, tzinfo=timezone.utc))
    for stmt in seen:
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        assert "workflow_tasks.organisation_id = " in sql and "IS DISTINCT FROM" in sql
