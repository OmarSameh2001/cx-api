"""E4.2: delegations (modules/delegations), what one does to the tasks that
open (workflows/approvals.py), and how they go back (workflows/returns.py). On
the SQLite of workflow_world.py: the requests, the engine and the job run for
real."""

import ast
import pathlib
from datetime import timedelta
from types import SimpleNamespace

import pytest
from loguru import logger
from sqlalchemy import event
from sqlalchemy.dialects import postgresql

import db as database
import main
from common import i18n
from config import WorkflowsEnv as Env
from modules.audit.model import AuditEvent
from modules.auth.dto import EmployeePrincipal
from modules.delegations import repository, service
from modules.delegations.model import TaskDelegation
from modules.employees import repository as employees_repo
from modules.notifications import templates
from modules.workflow_tasks import repository as tasks_repo
from modules.workflow_tasks import service as tasks_service
from modules.workflow_tasks.model import WorkflowTask
from modules.workflows import returns
from modules.workflows.model import WorkflowInstance
from tests.conftest import employee_token, make_form, republish
from tests.test_form_steps_e41 import begin, begun, desk, send  # noqa: F401  (desk is a fixture)
from tests.test_rls import render
from tests.test_sender_leaks_e37 import events, history
from tests.test_workflow_deadlines_e36 import HEAD, tick, within
from tests.test_workflow_leaks_e41 import log, seen  # noqa: F401  (log is a fixture)
from tests.test_workflow_tasks_e35 import (
    A, HOLDS_HR, HR, R, anonymise, approval, asks, call, decide, inbox, make_anonymous, office, person,  # noqa: F401
    reassign, refused, signed, someone, start, tasks,
)
from tests.workflow_world import ORG, OTHER, SECRET, document, node, world  # noqa: F401  (a fixture)

READ = "workflows:read"
ADMIN = 4
TO_6 = {"delegate_id": 6}


@pytest.fixture(autouse=True)
def clock(office, monkeypatch):  # noqa: F811
    monkeypatch.setattr(service, "_now", lambda: office.now)
    monkeypatch.setattr(repository, "lock_employee", lambda *a: None)
    return office


def request(world, who, method, path="", body=None, *, admin=False, permissions=(), units=(40, 50)):  # noqa: F811
    p = world.people[who]
    return world.client.request(method, f"/delegations{path}", json=body, headers=employee_token(
        id=who, organisation_id=p.organisation_id, role_id=p.role_id, unit_id=p.unit_id, permissions=permissions,
        is_admin=admin, assigned_unit_ids=units,
    ))


def away(world, who=3, to=6, *, starts=None, days=7, workflows=None, **more):  # noqa: F811
    body = {
        "delegate_id": to, "ends_at": (world.now + timedelta(days=days)).isoformat(), "workflow_ids": workflows,
        "starts_at": (world.now + timedelta(days=starts)).isoformat() if starts is not None else None, **more,
    }
    return request(world, who, "POST", "", body, admin=more.get("employee_id") is not None)


def gone(world, *args, **more):  # noqa: F811
    answer = away(world, *args, **more)
    assert answer.status_code == 201, answer.text
    return answer.json()


def no(answer, status, code):
    assert (answer.status_code, answer.json().get("error")) == (status, f"delegations.{code}"), answer.text


def go_back(world):  # noqa: F811
    """One run of the job that gives tasks back, by a worker of its own."""
    with world.engine.begin() as connection:  # who is active, for its query
        connection.exec_driver_sql("CREATE TABLE IF NOT EXISTS employees (id INTEGER PRIMARY KEY, is_active BOOLEAN)")
        for p in world.people.values():
            connection.exec_driver_sql("INSERT OR REPLACE INTO employees VALUES (?, ?)", (p.id, p.is_active))
    with database.system_session() as db:
        over = returns.due(db)
    return returns.run(over)


def who(world):  # noqa: F811
    """Each task's (assignee, whose it is)."""
    return [(t.assignee_id, t.delegated_from_id) for t in tasks(world)]


def delegations(world):  # noqa: F811
    return world.rows(TaskDelegation)


# --- setting one up ---


def test_an_employee_sets_their_own_and_the_delegate_hears_of_it(office):  # noqa: F811
    made = gone(office)
    assert (made["employee"], made["delegate"]) == ({"id": 3, "name": "P3"}, {"id": 6, "name": "P6"})
    assert (made["status"], made["workflows"], made["ended_at"], made["can_end"]) == ("active", None, None, True)
    assert made["created_by"]["id"] == 3
    [told] = office.told
    assert (told.recipient_id, told.template, told.link) == (6, "delegation.received", "/tasks/delegation")
    for locale in ("en", "ar"):
        text = templates.render(told.template, told.params, locale)
        assert "P3" in text.title and "2026-12-24 11:00" in text.body and "2026-12-31 11:00" in text.body  # Cairo's
    [entry] = [e for e in office.rows(AuditEvent) if e.action == "delegation.created"]
    assert (entry.entity_type, entry.entity_id, entry.organisation_id) == ("task_delegation", made["id"], ORG)
    assert entry.data["employee_id"] == 3 and entry.data["delegate_id"] == 6 and "P3" not in str(entry.data)


def test_an_admin_sets_somebody_else_s_and_both_hear_of_it(office):  # noqa: F811
    made = gone(office, ADMIN, 6, employee_id=3)
    assert (made["employee"]["id"], made["created_by"]["id"]) == (3, ADMIN)
    assert [(n.recipient_id, n.template) for n in office.told] == [
        (6, "delegation.received"), (3, "delegation.set_for_you"),
    ]
    for locale in ("en", "ar"):
        assert "P6" in templates.render("delegation.set_for_you", office.told[1].params, locale).title
    # a platform admin too, in their own organisation
    platform = employee_token(id=ADMIN, organisation_id=ORG, is_platform_admin=True)
    assert office.client.get("/delegations?scope=all", headers=platform).json()["total"] == 1


def test_only_the_organisation_s_admin_gives_themselves_somebody_s_tasks(office):  # noqa: F811
    """They open responses, which a platform admin can't all read."""
    body = {"employee_id": 3, "delegate_id": ADMIN, "ends_at": (office.now + timedelta(days=1)).isoformat()}

    def asked(**who_):
        return office.client.post("/delegations", json=body, headers=employee_token(
            id=ADMIN, organisation_id=ORG, unit_id=50, assigned_unit_ids=(40, 50), **who_))

    no(asked(is_platform_admin=True), 422, "delegate_invalid")
    assert delegations(office) == []
    assert asked(is_admin=True).status_code == 201


def test_nobody_else_sets_somebody_else_s(office):  # noqa: F811
    body = {"employee_id": 3, "delegate_id": 6, "ends_at": (office.now + timedelta(days=1)).isoformat()}
    no(request(office, 7, "POST", "", body, permissions=(READ, "workflows:publish")), 403, "admin_only")
    no(request(office, 7, "GET", "/workflows?employee_id=3"), 403, "admin_only")
    no(request(office, 7, "GET", "?scope=all"), 403, "admin_only")
    assert delegations(office) == []


@pytest.mark.parametrize("employee", [5, 90, 12345])  # inactive, another organisation's, nobody
def test_an_admin_gets_one_answer_for_whoever_it_cannot_be_for(office, employee):  # noqa: F811
    no(away(office, ADMIN, 6, employee_id=employee), 422, "employee_invalid")


@pytest.mark.parametrize("delegate, units", [
    (5, (40, 50)), (90, (40, 50)), (12345, (40, 50)), (3, (40, 50)),  # inactive, elsewhere, nobody, oneself
    (4, (40,)), (6, ()),  # not somebody the caller can find by name
])
def test_every_delegate_who_cannot_be_gets_the_same_answer(office, delegate, units):  # noqa: F811
    body = {"delegate_id": delegate, "ends_at": (office.now + timedelta(days=1)).isoformat()}
    no(request(office, 3, "POST", "", body, units=units), 422, "delegate_invalid")
    assert delegations(office) == [] and office.told == []


def test_the_times_have_to_make_sense(office):  # noqa: F811
    no(away(office, days=-1), 422, "ends_too_early")
    no(away(office, days=0), 422, "ends_too_early")
    no(away(office, starts=3, days=2), 422, "ends_too_early")
    no(away(office, days=367), 422, "too_long")
    no(away(office, starts=367, days=368), 422, "starts_too_late")
    for field in ("starts_at", "ends_at"):
        body = {"delegate_id": 6, "ends_at": "2026-12-30T00:00:00Z", field: "2026-12-29T00:00:00"}
        assert request(office, 3, "POST", "", body).status_code == 422  # no time zone
    for last in ("9999-12-31T23:59:59-10:00", "0001-01-01T00:00:00+10:00"):
        assert request(office, 3, "POST", "", {**TO_6, "ends_at": last}).status_code == 422
    made = gone(office, starts=-5, days=366)  # past: from now on
    assert made["starts_at"].startswith("2026-12-24T09:00:00")


@pytest.mark.parametrize("first, second, meet", [
    (None, None, True), (None, [1], True), ([1], None, True), ([1, 2], [2], True), ([1], [2], False),
])
def test_two_never_hold_for_the_same_workflow(office, first, second, meet):  # noqa: F811
    for id in (1, 2):
        office.publish(asks(approval()), id)
    made = request(office, 3, "POST", "", {
        **TO_6, "ends_at": (office.now + timedelta(days=5)).isoformat(), "workflow_ids": first}, permissions=(READ,))
    assert made.status_code == 201, made.text

    def another(starts, ends):
        return request(office, 3, "POST", "", {
            "delegate_id": 7, "starts_at": (office.now + timedelta(days=starts)).isoformat(),
            "ends_at": (office.now + timedelta(days=ends)).isoformat(), "workflow_ids": second}, permissions=(READ,))

    answer = another(4, 6)
    if meet:
        no(answer, 409, "overlaps")
    else:
        assert answer.status_code == 201
    assert another(5, 6).status_code == (201 if meet else 409)  # right after the first
    # somebody else's own doesn't count, nor one that was ended
    assert away(office, 7, 6).status_code == 201


def test_the_employee_is_held_before_the_others_are_read(office, monkeypatch):  # noqa: F811
    order = []
    monkeypatch.setattr(repository, "lock_employee", lambda db, who, org: order.append(("lock", who, org)))
    look = repository.at_the_same_time
    monkeypatch.setattr(repository, "at_the_same_time", lambda *a, **kw: order.append("look") or look(*a, **kw))
    gone(office)
    assert order == [("lock", 3, ORG), "look"]


# --- the workflows to choose from ---


def test_only_workflows_that_asked_them_something_are_on_offer(office):  # noqa: F811
    start(office, asks(approval()))  # asks 3
    office.publish(asks(approval(someone(4))), 2)
    assert request(office, 3, "GET", "/workflows").json() == [{"id": 1, "name": "W1"}]
    assert request(office, 7, "GET", "/workflows").json() == []
    everything = [{"id": 1, "name": "W1"}, {"id": 2, "name": "W2"}]
    assert request(office, 7, "GET", "/workflows", permissions=(READ,)).json() == everything
    assert request(office, ADMIN, "GET", "/workflows?employee_id=7", admin=True).json() == everything
    # one that isn't on offer and one that doesn't exist are answered alike
    for chosen in ([2], [99], [1, 2], [1, 1]):
        no(away(office, workflows=chosen), 422, "workflows_invalid")
    assert gone(office, workflows=[1])["workflows"] == [{"id": 1, "name": "W1"}]


def test_a_workflow_about_them_or_whose_turn_has_not_come_is_not_on_offer(office):  # noqa: F811
    start(office, asks(approval(someone(4), someone(3), mode="sequential")))
    assert request(office, 3, "GET", "/workflows").json() == []  # theirs is still pending
    with office.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE submissions SET subject_employee_id = 4")
    assert request(office, 4, "GET", "/workflows").json() == []


# --- who sees and ends which ---


def test_one_s_own_are_those_given_and_got(office):  # noqa: F811
    one = gone(office)["id"]
    two = gone(office, 7, 3, starts=2)["id"]
    three = gone(office, 8, 7)["id"]

    def listed(who, query="", **more):
        return [d["id"] for d in request(office, who, "GET", query, **more).json()["items"]]

    assert (listed(3), listed(6), listed(7), listed(4)) == ([one, two], [one], [three, two], [])
    assert listed(ADMIN, "?scope=all", admin=True) == [one, three, two]
    office.later(days=8)
    assert listed(3) == []
    assert set(listed(3, "?ended=true")) == {one, two}
    assert request(office, 3, "GET", "?ended=true&limit=1").json()["total"] == 2


def test_who_may_end_it(office):  # noqa: F811
    made = gone(office)["id"]
    no(request(office, 6, "POST", f"/{made}/end"), 403, "not_yours_to_end")
    no(request(office, 7, "POST", f"/{made}/end", permissions=(READ,)), 404, "not_found")
    no(request(office, 3, "POST", "/9999/end"), 404, "not_found")
    assert request(office, 6, "GET").json()["items"][0]["can_end"] is False
    first = request(office, 3, "POST", f"/{made}/end").json()
    assert (first["status"], first["can_end"]) == ("ended", False) and first["ended_at"]
    office.later(hours=1)
    assert request(office, ADMIN, "POST", f"/{made}/end", admin=True).json()["ended_at"] == first["ended_at"]
    assert [e.action for e in office.rows(AuditEvent)].count("delegation.ended") == 1


def test_another_organisation_knows_nothing_of_it(office):  # noqa: F811
    made = gone(office)["id"]
    no(request(office, 90, "POST", f"/{made}/end", admin=True), 404, "not_found")
    for query in ("", "?scope=all", "?scope=all&ended=true"):
        assert request(office, 90, "GET", query, admin=True).json()["total"] == 0
    assert request(office, 90, "GET", "/workflows", admin=True).json() == []
    no(away(office, 90, 90, employee_id=3), 422, "employee_invalid")
    for delegate in (3, 6):  # ours, asked for by an admin of theirs
        body = {"delegate_id": delegate, "ends_at": (office.now + timedelta(days=1)).isoformat()}
        no(request(office, 90, "POST", "", body, admin=True), 422, "delegate_invalid")
    assert [d.ended_at for d in delegations(office)] == [None]
    for method, path in (("GET", ""), ("GET", "/workflows"), ("POST", ""), ("POST", f"/{made}/end")):
        assert office.client.request(method, f"/delegations{path}", json={}).status_code == 401
    paths = {(m, r.path) for r in main.app.routes if r.path.startswith("/delegations") for m in r.methods}
    assert len(paths) == 4  # the ones above


# --- a task that opens ---


def test_a_task_that_opens_goes_to_the_delegate_and_names_both(office):  # noqa: F811
    made = gone(office)["id"]
    before = len(office.told)
    [task] = start(office, asks(approval()))
    assert (task.assignee_id, task.delegated_from_id, task.delegation_id) == (6, 3, made)
    assert "reassigned" not in task.trace and task.trace["path"] == [3]
    assert [(n.recipient_id, n.template) for n in office.told[before:]] == [(6, "workflow.approval")]
    [entry] = office.log("workflow.task_delegated")
    assert entry.actor_id is None and {k: entry.data[k] for k in (
        "task_id", "node", "from_employee", "to_employee", "delegation_id")} == {
        "task_id": task.id, "node": "ask", "from_employee": 3, "to_employee": 6, "delegation_id": made}
    # it is the delegate's alone
    assert (inbox(office, 3), inbox(office, 6)) == ([], [task.id])
    refused(call(office, 3, "GET", f"/{task.id}"), 404, "not_found")
    refused(decide(office, 3, task.id), 404, "not_found")
    assert decide(office, 6, task.id).status_code == 200
    page, [listed], entry = seen(office, 8, tasks(office)[0], READ)
    for shown in (page, listed, entry):
        assert (shown["assignee"]["id"], shown["on_behalf_of"]) == (6, {"id": 3, "name": "P3"})
    assert entry["decided_by"]["id"] == 6


def test_it_holds_only_in_its_time_and_for_its_workflows(office):  # noqa: F811
    for id in (1, 2):
        office.publish(asks(approval()), id)
    body = {**TO_6, "starts_at": (office.now + timedelta(days=1)).isoformat(),
            "ends_at": (office.now + timedelta(days=2)).isoformat(), "workflow_ids": [2]}
    assert request(office, 3, "POST", "", body, permissions=(READ,)).status_code == 201
    office.event()
    office.run()
    assert who(office) == [(3, None), (3, None)]  # not yet
    office.later(days=1)
    office.respond(501)
    office.event(submission=501, id=78)
    office.run()
    workflows = {i.id: i.workflow_id for i in office.instances}
    later = {workflows[t.instance_id]: t.assignee_id for t in tasks(office)[2:]}
    assert later == {1: 3, 2: 6}  # the open ones stay, and workflow 1 isn't meant


def test_in_turn_it_goes_when_the_turn_comes(office):  # noqa: F811
    first, _ = start(office, asks(approval(someone(4), someone(3), mode="sequential")))
    gone(office)
    decide(office, 4, first.id)
    office.later(minutes=1)
    office.run()
    assert who(office) == [(4, None), (6, 3)] and inbox(office, 6) == [2]


def test_one_hop_only(office):  # noqa: F811
    gone(office)
    gone(office, 6, 7)
    start(office, asks(approval()))
    assert who(office) == [(6, 3)]


@pytest.mark.parametrize("why", ["inactive", "subject", "sender", "anonymous", "ended"])
def test_it_stays_silently(office, why):  # noqa: F811
    to = 2 if why == "sender" else 6
    made = gone(office, to=to)["id"]
    if why == "inactive":
        office.people[6].is_active = False
    elif why == "subject":
        office.submission.subject_employee_id = 6
    elif why == "anonymous":
        make_anonymous(office)
    elif why == "ended":
        request(office, 3, "POST", f"/{made}/end")
    doc = asks(approval(someone(3)))  # found also where the sender isn't known
    [task] = start(office, doc)
    assert (task.assignee_id, task.delegated_from_id, task.delegation_id) == (3, None, None)
    assert office.log("workflow.task_delegated") == [] and "delegat" not in str(task.trace)
    shown = call(office, 3, "GET", f"/{task.id}").json()
    assert shown["on_behalf_of"] is None and "delegat" not in str(shown)


def test_who_sent_it_may_do_a_task_about_it(office):  # noqa: F811
    """As when an admin gives it to them: they only can't approve it."""
    gone(office, to=2)
    start(office, document(node("ask", "task", assignees=[someone(3)]), node("ok", "end"),
                           links=[("t", "next", "ask"), ("ask", "next", "ok")]))
    assert who(office) == [(2, 3)]


def test_what_is_the_sender_s_own_stays_theirs(office):  # noqa: F811
    gone(office, 2, 6)
    start(office, document(node("ask", "task", assignees=[{"kind": "requester"}]), node("ok", "end"),
                           links=[("t", "next", "ask"), ("ask", "next", "ok")]))
    assert who(office) == [(2, None)]


def test_a_returned_response_stays_its_sender_s(office):  # noqa: F811
    gone(office, 2, 6)
    [task] = start(office, asks(approval(on_reject="return")))
    decide(office, 3, task.id, R)
    office.later(minutes=1)
    office.run()
    assert tasks(office)[1].kind == "revision" and who(office)[1] == (2, None)


def test_a_role_s_task_is_still_for_the_role(office):  # noqa: F811
    gone(office, 6, 3)
    start(office, asks(approval(HOLDS_HR)))
    assert who(office) == [(None, None)] and inbox(office, 3) == [] and len(inbox(office, 6)) == 1


def test_one_an_admin_gave_them_by_name_stays(office):  # noqa: F811
    first, second = start(office, asks(approval(someone(4), someone(8), mode="sequential")))
    gone(office)
    assert reassign(office, second.id, 3).status_code == 200
    decide(office, 4, first.id)
    office.later(minutes=1)
    office.run()
    assert who(office)[1] == (3, None)


@pytest.mark.parametrize("mode", ["all", "majority", "sequential"])
def test_who_is_asked_themselves_gets_no_second_vote(office, mode):  # noqa: F811
    gone(office, 3, 6)
    start(office, asks(approval(someone(3), someone(6), mode=mode)))
    assert who(office) == [(3, None), (6, None)]


def test_two_who_are_away_have_one_vote_through_the_same_delegate(office):  # noqa: F811
    gone(office, 3, 6)
    gone(office, 4, 6)
    start(office, asks(approval(someone(3), someone(4), mode="all")))
    assert who(office) == [(6, 3), (4, None)]


def test_who_is_away_has_a_vote_already(office):  # noqa: F811
    """3's vote is with 6, so 4's can't go to 3, by a delegation or an admin."""
    gone(office, 3, 6)
    gone(office, 4, 3)
    start(office, asks(approval(someone(3), someone(4), mode="all")))
    assert who(office) == [(6, 3), (4, None)]
    refused(reassign(office, 2, 3), 422, "already_asked")
    refused(reassign(office, 2, 6), 422, "already_asked")


def test_an_escalation_passes_over_whose_vote_a_delegate_has(office):  # noqa: F811
    gone(office, 3, 6)
    start(office, asks(approval(someone(3), someone(7), mode="all", deadline=within(1, escalation=HEAD))))
    office.later(hours=2)
    tick(office)
    assert who(office) == [(6, 3), (7, None)]  # 3 heads the unit
    [entry] = office.log("workflow.deadline_passed")
    assert entry.data["reason"] == "already_asked"


def test_one_that_is_given_on_is_nobody_s_by_delegation(office):  # noqa: F811
    gone(office)
    [task] = start(office, asks(approval()))
    said = len(office.announced)
    read = reassign(office, task.id, 7)
    assert len(office.announced) == said + 1  # a chart of whose tasks are open (T4.7.6)
    assert read.status_code == 200 and read.json()["on_behalf_of"] is None
    [task] = tasks(office)
    assert (task.assignee_id, task.delegated_from_id, task.delegation_id) == (7, None, None)
    office.later(days=8)
    assert go_back(office) == {"returned": 0, "skipped": 0, "failed": 0}


# --- when it is over ---


@pytest.mark.parametrize("how", ["its time passed", "ended", "gone"])
def test_what_is_open_goes_back(office, how):  # noqa: F811
    made = gone(office)["id"]
    [task] = start(office, asks(approval(deadline=within(30, "days"))))
    assert go_back(office) == {"returned": 0, "skipped": 0, "failed": 0}
    if how == "ended":
        request(office, 3, "POST", f"/{made}/end")
    elif how == "gone":  # with its delegate, whom the foreign keys take out of the task
        with office.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM task_delegations")
            connection.exec_driver_sql("UPDATE workflow_tasks SET delegation_id = NULL, assignee_id = NULL")
    else:
        office.later(days=8)
    before = len(office.told)
    assert go_back(office) == {"returned": 1, "skipped": 0, "failed": 0}
    [back] = tasks(office)
    assert (back.assignee_id, back.delegated_from_id, back.delegation_id) == (3, None, None)
    assert (back.due_at, back.timer_at, back.trace) == (task.due_at, task.timer_at, task.trace)
    [note] = office.told[before:]
    assert (note.recipient_id, note.template, note.link) == (3, "workflow.approval_due", f"/tasks/{task.id}")
    [entry] = office.log("workflow.task_undelegated")
    assert (entry.data.get("from_employee"), entry.data["to_employee"]) == (None if how == "gone" else 6, 3)
    refused(call(office, 6, "GET", f"/{task.id}"), 404, "not_found")
    refused(decide(office, 6, task.id), 404, "not_found")
    assert decide(office, 3, task.id).status_code == 200
    assert go_back(office) == {"returned": 0, "skipped": 0, "failed": 0}


def test_it_goes_back_when_the_delegate_is_deactivated(office):  # noqa: F811
    gone(office)
    [task] = start(office, asks(approval()))
    office.people[6].is_active = False
    before, said = len(office.told), len(office.announced)
    assert go_back(office) == {"returned": 1, "skipped": 0, "failed": 0}
    assert len(office.announced) == said + 1
    assert who(office) == [(3, None)]
    [note] = office.told[before:]
    assert (note.recipient_id, note.template) == (3, "workflow.approval")
    assert decide(office, 3, task.id).status_code == 200
    assert go_back(office) == {"returned": 0, "skipped": 0, "failed": 0}


OVER = ("its time passed", "ended", "gone")


def is_over(world, how, made):  # noqa: F811
    """The delegation is, and the job hasn't run since."""
    if how == "ended":
        request(world, 3, "POST", f"/{made}/end")
    elif how == "gone":
        with world.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM task_delegations")
            connection.exec_driver_sql("UPDATE workflow_tasks SET delegation_id = NULL")
    else:
        world.later(days=7)  # to the second


@pytest.mark.parametrize("how", OVER)
def test_the_delegate_loses_it_at_once(office, how):  # noqa: F811
    made = gone(office)["id"]
    [task] = start(office, asks(approval(deadline=within(30, "days"))))
    assert inbox(office, 6) == [task.id]
    is_over(office, how, made)
    for who_, what in ((6, "theirs no more"), (3, "not yet")):
        assert (inbox(office, who_), call(office, who_, "GET").json()["total"]) == ([], 0), what
        for method, path, body in (
            ("GET", "", None), ("GET", "/history", None), ("POST", "/claim", None), ("POST", "/pause", None),
            ("POST", "/decide", {"outcome": A, "decision_key": "key-00000001"}),
        ):
            refused(call(office, who_, method, f"/{task.id}{path}", body), 404, "not_found")
    with database.SessionLocal() as db:
        assert tasks_service.shown_files(db, 500, principal(6)) == set()
    # whoever looks after the workflows sees it as before, without what it is about
    page = call(office, 6, "GET", f"/{task.id}", None, READ).json()
    assert page["request"] is None and not (page["can_decide"] or page["can_claim"])
    go_back(office)
    assert inbox(office, 3) == [task.id]


def test_once_it_is_over_the_delegate_is_told_no_more_than_others(office):  # noqa: F811
    """The sender's manager had it: with workflows:read they saw their own name."""
    gone(office)
    start(office, asks(approval()))
    make_anonymous(office)
    assert call(office, 6, "GET", "/1", None, READ).json()["assignee"]["id"] == 6
    office.later(days=8)
    assert call(office, 6, "GET", "/1", None, READ).json()["assignee"] is None


@pytest.mark.parametrize("how", OVER)
def test_what_the_delegate_decided_shows_only_that(office, monkeypatch, how):  # noqa: F811
    """As after the workflow's end, though it still waits for somebody."""
    made = gone(office)["id"]
    start(office, asks(approval(someone(3), someone(4), someone(7), mode="all")))
    decide(office, 6, 1, comment="Mine")
    decide(office, 4, 2, comment="Theirs")
    reviewing = []
    monkeypatch.setattr(tasks_service, "_may_review", lambda db, instance, employee: employee.id in reviewing)
    files = []
    monkeypatch.setattr(tasks_service, "_shown_fields", lambda submission: files.append(submission.id) or [])

    def read():
        page = call(office, 6, "GET", "/1").json()
        past = {e["task_id"]: e["comment"] for e in call(office, 6, "GET", "/1/history").json()}
        files.clear()
        with database.SessionLocal() as db:
            tasks_service.shown_files(db, 500, principal(6))
        return page, past, bool(files)

    page, past, opened = read()
    assert page["request"] is not None and past == {1: "Mine", 2: "Theirs", 3: None} and opened
    is_over(office, how, made)
    page, past, opened = read()
    assert (page["request"], page["comment"], page["outcome"]) == (None, "Mine", A)
    assert page["why"]["conditions"] == [] and past == {1: "Mine", 2: None, 3: None} and not opened
    reviewing.append(6)
    assert read()[0]["request"] is not None


def principal(id):
    return EmployeePrincipal(id=id, jti="", organisation_id=ORG, role_id=HR, unit_id=40)


def test_a_list_asks_as_often_however_many_there_are(office):  # noqa: F811
    asked = []
    event.listen(office.engine, "before_cursor_execute", lambda *a: asked.append(a[2]))
    gone(office)
    counts = []
    for id in range(501, 505):
        office.respond(id)
        office.publish(asks(approval()), id)
        office.event(submission=id, id=id)
        office.run()
        asked.clear()
        assert len(inbox(office, 6)) >= len(counts) + 1
        counts.append(len(asked))
    assert len(set(counts)) == 1


def test_who_no_longer_has_a_form_is_not_answering_it(desk, clock):  # noqa: F811
    made = gone(desk)["id"]
    begun(desk, 6, begin(desk))

    def answering():
        with database.SessionLocal() as db:
            return tasks_repo.is_answering(db, 8, 6, ORG, desk.now)

    assert answering()
    is_over(desk, "ended", made)
    assert not answering()
    refused(call(desk, 6, "POST", "/1/answer"), 404, "not_found")


def test_a_deleted_employee_s_open_tasks_are_nobody_s(office):  # noqa: F811
    """Not the delegate's for good, as the foreign keys alone would leave them."""
    gone(office)
    start(office, asks(approval(someone(3), someone(4), mode="all")))
    with database.SystemSession() as db:
        deleted = []
        fake = SimpleNamespace(execute=db.execute, delete=deleted.append)
        for person_ in (office.people[90], office.people[3]):  # of another organisation: nothing
            employees_repo.delete_employee(fake, person_)
            if person_.id == 90:
                assert db.get(WorkflowTask, 1).assignee_id == 6
                db.expire_all()
        assert deleted == [office.people[90], office.people[3]]
        db.commit()
    with office.engine.begin() as connection:  # what the foreign keys do
        connection.exec_driver_sql("DELETE FROM task_delegations")
        connection.exec_driver_sql("UPDATE workflow_tasks SET delegation_id = NULL, delegated_from_id = NULL")
    assert who(office) == [(None, None), (4, None)] and inbox(office, 6) == []
    refused(call(office, 6, "GET", "/1"), 404, "not_found")
    assert go_back(office) == {"returned": 0, "skipped": 0, "failed": 0}
    assert reassign(office, 1, 7).status_code == 200 and inbox(office, 7) == [1]


def without(world, id):  # noqa: F811
    """This employee is deleted, with what the foreign keys do."""
    with database.SystemSession() as db:
        employees_repo.delete_employee(SimpleNamespace(execute=db.execute, delete=lambda row: None), world.people[id])
        db.commit()
    with world.engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM task_delegations WHERE employee_id = ?", (id,))
        connection.exec_driver_sql(
            "UPDATE workflow_tasks SET delegation_id = NULL, delegated_from_id = NULL WHERE delegated_from_id = ?", (id,))


def test_a_deleted_employee_s_decided_tasks_open_nothing_again(office, monkeypatch):  # noqa: F811
    gone(office)
    start(office, asks(approval(someone(3), someone(4), someone(7), mode="all")))
    decide(office, 6, 1, comment="Mine")
    decide(office, 4, 2, comment="Theirs")
    before = tasks(office)
    monkeypatch.setattr(tasks_service, "_may_review", lambda *a: False)
    why = call(office, 6, "GET", "/1").json()["why"]
    without(office, 90)  # of another organisation: nothing
    assert tasks(office) == before
    without(office, 3)
    page = call(office, 6, "GET", "/1").json()
    assert (page["request"], page["comment"], page["on_behalf_of"]) == (None, "Mine", None) and page["why"] == why
    assert [e["comment"] for e in call(office, 6, "GET", "/1/history").json()] == ["Mine", None, None]
    with database.SessionLocal() as db:
        assert tasks_service.shown_files(db, 500, principal(6)) == set()
    # everybody else's are as they were
    assert [t.trace for t in tasks(office)[1:]] == [t.trace for t in before[1:]]
    assert call(office, 4, "GET", "/2").json()["request"] is not None


def test_what_retention_forgot_stays_forgotten(office):  # noqa: F811
    """The note alone doesn't make it one whose voter is known."""
    gone(office)
    start(office, asks(approval(someone(3), someone(4), mode="all", deadline=within(1, escalation=HEAD))))
    anonymise(office)  # while it is open
    decide(office, 6, 1)
    without(office, 3)
    assert tasks(office)[0].trace == {"delegation_gone": True}
    refused(reassign(office, 2, 7), 409, "not_reassignable")
    office.later(hours=2)
    tick(office)
    [entry] = office.log("workflow.deadline_passed")
    assert entry.data["reason"] == "votes_unknown"


def test_what_was_decided_stays_and_says_for_whom(office):  # noqa: F811
    gone(office)
    [task] = start(office, asks(approval(someone(3), someone(4), mode="all")))[:1]
    decide(office, 6, task.id)
    office.later(days=8)
    go_back(office)
    assert who(office)[0] == (6, 3)


def test_also_once_the_subscription_has_ended(office):  # noqa: F811
    gone(office)
    start(office, asks(approval()))
    with office.engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO organisations VALUES (10, '2026-12-25')")
    office.later(days=8)
    assert go_back(office)["returned"] == 1


def test_one_that_fails_does_not_stop_the_others(office, monkeypatch):  # noqa: F811
    gone(office)
    office.publish(asks(approval()), 1)
    office.publish(asks(approval()), 2)
    office.event()
    office.run()
    office.later(days=8)
    record = returns.record

    def breaks(db, instance, *args, **data):
        if instance.id == 1:
            raise RuntimeError(SECRET)
        return record(db, instance, *args, **data)

    monkeypatch.setattr(returns, "record", breaks)
    assert go_back(office) == {"returned": 1, "skipped": 0, "failed": 1}
    assert who(office) == [(6, 3), (3, None)]
    monkeypatch.setattr(returns, "record", record)
    assert go_back(office)["returned"] == 1 and who(office) == [(3, None), (3, None)]


def test_it_goes_back_also_when_nobody_can_be_told(office, monkeypatch):  # noqa: F811
    gone(office)
    start(office, asks(approval()))
    office.later(days=8)
    told = len(office.told)

    def fails(step, task):
        step.db.add(WorkflowTask())  # what it began is undone with it
        raise RuntimeError(SECRET)

    monkeypatch.setattr(returns.messages, "handed_over", fails)
    lines = []
    sink = logger.add(lines.append)
    assert go_back(office) == {"returned": 1, "skipped": 0, "failed": 0}
    logger.remove(sink)
    assert who(office) == [(3, None)] and len(office.told) == told
    assert len(office.log("workflow.task_undelegated")) == 1
    assert any("nobody was told" in line for line in lines) and SECRET not in "".join(lines)


def test_one_that_always_fails_lets_the_others_have_their_turn(office, monkeypatch):  # noqa: F811
    gone(office)
    for id in (1, 2):
        office.publish(asks(approval()), id)
    office.event()
    office.run()
    office.later(days=8)
    record = returns.record
    monkeypatch.setattr(Env, "WORKFLOWS_DEADLINE_BATCH_SIZE", 1)
    monkeypatch.setattr(returns, "record", lambda db, instance, *a, **data: (
        1 / 0 if instance.id == 1 else record(db, instance, *a, **data)))
    for _ in range(200):  # one is looked at in each run, and the first comes before the second
        if go_back(office)["returned"]:
            break
    assert who(office) == [(6, 3), (3, None)]


def test_the_queue_has_the_organisations_take_turns_on_postgres():
    sent = []

    class Asked:
        def execute(self, stmt):
            sent.append(" ".join(str(stmt.compile(dialect=postgresql.dialect())).split()))
            return []

    from tests.test_workflow_deadlines_e36 import at
    assert tasks_repo.delegations_over(Asked(), now=at(24, 9), limit=5) == []
    assert "PARTITION BY workflow_tasks.organisation_id" in sent[0] and "LEFT OUTER JOIN task_delegations" in sent[0]
    assert "subscription_end" not in sent[0]


# --- a form step ---


def test_the_delegate_fills_in_a_form_and_loses_what_they_began(desk, clock):  # noqa: F811
    gone(desk)
    task = begin(desk)
    assert who(desk) == [(6, 3)]
    begun(desk, 6, task)
    desk.later(days=8)
    go_back(desk)
    [back] = tasks(desk)
    assert (back.assignee_id, back.answer_submission_id) == (3, None)
    assert begun(desk, 3, task)


def test_a_form_that_was_sent_does_not_go_back(desk, clock):  # noqa: F811
    gone(desk)
    task = begin(desk)
    sent = begun(desk, 6, task)
    desk.submissions[sent].status = "submitted"  # the relay hasn't closed the task yet
    desk.later(days=8)
    assert go_back(desk) == {"returned": 0, "skipped": 1, "failed": 0}
    send(desk, sent)
    assert tasks(desk)[0].status == "done" and who(desk) == [(6, 3)]


# --- what must not be told ---


def test_whose_it_was_is_not_told_once_it_would_say_who_sent_it(office):  # noqa: F811
    """The sender's manager: also not to the delegate."""
    gone(office)
    [task] = start(office, asks(approval(), ))
    make_anonymous(office)
    page, [listed], entry = seen(office, 8, task, READ)
    for shown in (page, listed, entry):
        assert shown["assignee"] is None and shown["on_behalf_of"] is None and "P3" not in str(shown)
    mine = call(office, 6, "GET", f"/{task.id}").json()
    assert mine["assignee"]["id"] == 6 and mine["on_behalf_of"] is None and "P3" not in str(mine)
    [past] = call(office, 6, "GET", f"/{task.id}/history").json()
    assert past["on_behalf_of"] is None
    assert call(office, 6, "GET").json()["items"][0]["on_behalf_of"] is None


def test_who_has_it_still_reads_whom_the_workflow_named(office):  # noqa: F811
    gone(office)
    [task] = start(office, asks(approval(someone(3))))
    make_anonymous(office)
    assert call(office, 6, "GET", f"/{task.id}").json()["on_behalf_of"]["id"] == 3
    others = str(seen(office, 8, task, READ))
    assert "P3" not in others and "P6" not in others


@pytest.mark.parametrize("status", ["open", "done"])
def test_an_admin_can_not_tell_whether_a_delegation_was_followed(log, clock, status):  # noqa: F811
    """It isn't when the delegate sent the response, and the admin sees the
    delegation: everything else reads the same."""
    def told(delegate):
        with log.engine.begin() as connection:
            for table in ("workflow_tasks", "workflow_instances", "task_delegations", "audit_events", "workflows",
                          "workflow_versions", "notifications"):
                connection.exec_driver_sql(f"DELETE FROM {table}")
        log.form.settings = {}
        gone(log, to=delegate)
        [task] = start(log, asks(approval(someone(3))))
        assert task.assignee_id == (3 if delegate == 2 else delegate)
        if status == "done":
            assert decide(log, task.assignee_id, task.id).status_code == 200
        make_anonymous(log)
        runs = log.client.get(f"/workflow-instances/{task.instance_id}", headers=signed(log, 8, READ)).json()
        del runs["started_at"]  # the real clock's, in SQLite
        entries = [
            {k: v for k, v in e.items() if k not in ("id", "occurred_at")} for e in events(log)
            if not e["action"].startswith("delegation.")
        ]
        moved = reassign(log, task.id, 3)
        return [seen(log, 8, task, READ, "workflows:publish"), runs, entries, (moved.status_code, moved.json())]

    with log.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE submissions SET respondent_key = ''")
    assert told(2) == told(6)


def test_an_admin_is_not_told_either_by_what_they_may_give(office):  # noqa: F811
    """3's vote is with 6 as the sender's manager: that 3 is asked isn't said."""
    gone(office)
    start(office, asks(approval({"kind": "manager"}, someone(7), mode="all")))
    make_anonymous(office)
    refused(reassign(office, 2, 3), 409, "not_reassignable")
    refused(reassign(office, 2, 4), 409, "not_reassignable")


def test_retention_forgets_whose_it_was(office):  # noqa: F811
    gone(office)
    gone(office, 4, 7)
    start(office, asks(approval(someone(3), someone(4), mode="all")))
    decide(office, 6, 1)
    anonymise(office)
    done, waiting = tasks(office)
    assert (done.assignee_id, done.delegated_from_id, done.delegation_id) == (None, None, None)
    assert (waiting.assignee_id, waiting.delegated_from_id) == (7, 4) and waiting.delegation_id
    office.later(days=8)
    assert go_back(office)["returned"] == 1 and who(office)[1] == (4, None)


def test_the_log_does_not_name_them_on_a_form_that_is_anonymous_now(log, clock):  # noqa: F811
    gone(log)
    begin(log)
    log.later(days=8)
    go_back(log)

    def told(items):
        return [
            [e["data"].get(k) for k in ("from_employee", "to_employee", "delegation_id")]
            for action in ("workflow.task_delegated", "workflow.task_undelegated")
            for e in items if e["action"] == action
        ]

    assert told(events(log)) == told(history(log)) == [[3, 6, 1], [6, 3, 1]]
    log.other.settings = {"anonymous": True}
    assert told(events(log)) == told(history(log)) == [[None] * 3] * 2


@pytest.mark.parametrize("query", [
    "?limit=100", "?actions=workflow.task_delegated", "?entity_type=workflow_instance&entity_id=1", "?actor_id=3",
])
def test_the_log_leaves_out_a_delegation_about_an_anonymous_response(log, clock, query):  # noqa: F811
    """Next to delegation.created it would say who the approver was."""
    gone(log)
    start(log, asks(approval()))
    log.later(days=8)
    go_back(log)
    moves = {"workflow.task_delegated", "workflow.task_undelegated"}
    assert moves <= {e["action"] for e in events(log)} and moves <= {e["action"] for e in history(log)}
    make_anonymous(log)
    for items in (events(log, query), history(log)):
        assert not moves & {e["action"] for e in items}
    assert "workflow.instance_started" in {e["action"] for e in history(log)}


def test_the_neighbours_of_a_decision_do_not_tell_its_time(office):  # noqa: F811
    """Listed by what is told: 2's time is only a day, between 1 and 3."""
    named = republished(office)
    for id in (1, 2, 3):
        office.respond(500 + id)
        if id != 2:
            office.submissions[500 + id].form = named
        with office.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM submissions WHERE id = ?", (500 + id,))
            connection.exec_driver_sql("INSERT INTO submissions (id, form_id, organisation_id, user_id) "
                                       "VALUES (?, ?, 10, 2)", (500 + id, 7 if id == 2 else 70))
        office.publish(asks(approval(someone(3))), id)
        with database.SystemSession() as db:
            db.add(WorkflowInstance(id=id, organisation_id=ORG, workflow_id=id, version_id=id * 100 + 1,
                                    submission_id=500 + id, requester_id=2, current_node_id="ask", status="waiting",
                                    round=1, available_at=office.now))
            db.flush()
            db.add(WorkflowTask(id=id, organisation_id=ORG, instance_id=id, node_id="ask", round=1, position=0,
                                kind="approval", status="open", assignee_id=3, trace={"kind": "employee"},
                                opened_at=office.now))
            db.commit()
        office.later(minutes=1)
        assert decide(office, 3, id).status_code == 200
    everyone = "?scope=all&status=done"
    assert inbox(office, 8, everyone, READ) == [3, 2, 1]
    make_anonymous_one(office)
    told = call(office, 8, "GET", everyone, None, READ).json()["items"]
    assert [t["id"] for t in told] == [3, 1, 2]
    times = [t["decided_at"] for t in told]
    assert times == sorted(times, reverse=True) and times[2][11:19] == "00:00:00"
    assert [inbox(office, 8, f"{everyone}&limit=1&offset={i}", READ) for i in range(3)] == [[3], [1], [2]]
    # one's own are by the time, in either list
    assert inbox(office, 3, everyone, READ) == inbox(office, 3, "?status=done") == [3, 2, 1]


def republished(world):  # noqa: F811
    """Another form, which stays a named one."""
    other = make_form(published=False, id=70, type="questionnaire", sections=None, settings={}, created_by=9)
    other.fields = world.form.fields[:0]
    republish(other)
    with world.engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO forms (id, name, type, settings, created_by) "
                                   "VALUES (70, 'Other', 'questionnaire', '{}', 9)")
    return other


def make_anonymous_one(world):  # noqa: F811
    world.form.settings = {"anonymous": True}
    with world.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE forms SET settings = '{\"anonymous\": true}' WHERE id = 7")


def test_the_order_of_everyone_s_on_postgres():
    sent = []

    class Asked:
        def execute(self, stmt):
            sent.append(" ".join(str(stmt.compile(dialect=postgresql.dialect())).split()))
            return SimpleNamespace(all=lambda: [])

        def scalar(self, stmt):
            return 0

    from tests.test_workflow_deadlines_e36 import at
    for everyone in (True, False):
        tasks_repo.list_tasks(Asked(), principal(6), everyone=everyone, done=True, limit=5, offset=0, now=at(24, 9))
    assert "date_trunc(" in sent[0] and "date_trunc(" not in sent[1]
    assert sent[0].split("LIMIT")[0].rstrip().endswith("workflow_tasks.id DESC")


# --- the names in the audit log ---


def names_of(page):
    return {int(i): name for i, name in page["names"].get("employee", {}).items()}


def whole(world, path="/audit/events?limit=100", who=8):  # noqa: F811
    answer = world.client.get(path, headers=signed(world, who, "audit:read", READ))
    assert answer.status_code == 200, answer.text
    return answer.json()


@pytest.mark.parametrize("query, expected", [
    ("?actions=workflow.task_delegated", {3, 6}), ("?actions=workflow.task_undelegated", {3, 6}),
    ("?actions=workflow.task_reassigned", {3, 7, 8}), ("?actions=delegation.created", {3, 6}),
])
def test_the_log_names_both_people(log, clock, query, expected):  # noqa: F811
    gone(log)
    start(log, asks(approval()))
    log.later(days=8)
    go_back(log)
    assert reassign(log, 1, 7).status_code == 200
    log.asked.clear()
    page = whole(log, f"/audit/events{query}")
    assert len(page["items"]) == 1, page["items"]
    assert set(names_of(page)) == expected and len(log.asked) == 1  # with one query


def test_an_admin_s_own_entry_names_all_three(log, clock):  # noqa: F811
    gone(log, ADMIN, 6, employee_id=3)
    assert set(names_of(whole(log, "/audit/events?actions=delegation.created"))) == {ADMIN, 3, 6}


def test_a_name_that_was_taken_out_is_not_in_the_map(log, clock):  # noqa: F811
    gone(log)
    begin(log)
    assert reassign(log, 1, 7).status_code == 200
    with log.engine.begin() as connection:  # which names 3 and 6 itself
        connection.exec_driver_sql("DELETE FROM audit_events WHERE action = 'delegation.created'")
    assert {3, 6, 7} <= set(names_of(whole(log)))
    log.other.settings = {"anonymous": True}  # the form that the step asks for
    assert not {3, 6, 7} & set(names_of(whole(log)))
    log.other.settings = {}
    make_anonymous(log)  # the response itself
    assert not {3, 6, 7} & set(names_of(whole(log)))


def test_a_record_s_history_is_as_it_was(log, clock):  # noqa: F811
    """It has no names for the ids in an entry, which the audit log is for."""
    gone(log)
    start(log, asks(approval()))
    page = whole(log, "/audit/records/workflow_instance/1?limit=100")
    assert any(e["action"] == "workflow.task_delegated" for e in page["items"]) and names_of(page) == {}


# --- the rest ---


def test_the_migration_makes_the_table_the_model_has():
    sql = render("upgrade", "8f9a0b1c2d3e", "9a0b1c2d3e4f")
    table = TaskDelegation.__table__
    assert all(f"\n    {c.name} " in sql for c in table.c)
    assert all(c.name in sql for c in table.constraints if c.name and not c.name.startswith("pk_"))
    for index in table.indexes:
        assert f"CREATE INDEX {index.name} ON task_delegations ({', '.join(c.name for c in index.columns)})" in sql
    assert "GRANT SELECT, INSERT, UPDATE ON public.task_delegations TO cx_app" in sql
    for name in ("delegated_from_id", "delegation_id"):
        [key] = WorkflowTask.__table__.c[name].foreign_keys
        assert key.ondelete == "SET NULL"
    down = render("downgrade", "9a0b1c2d3e4f", "8f9a0b1c2d3e")
    assert "DROP TABLE task_delegations" in down
    # a form that was sent stays with who sent it, or finish_form would pass it over
    back = next(s for s in down.split(";") if "UPDATE workflow_tasks SET assignee_id" in s)
    assert "AND NOT EXISTS (SELECT 1 FROM submissions s WHERE s.id = workflow_tasks.answer_submission_id " \
           "AND s.status IN ('submitted', 'late'))" in back


def test_every_message_is_used():
    text = pathlib.Path(service.__file__).read_text(encoding="utf-8")
    used = {n.value for n in ast.walk(ast.parse(text)) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    codes = {c for c in i18n.codes() if c.startswith("delegations.")}
    assert codes and codes == {u for u in used if u.startswith("delegations.")}


def test_the_employee_s_row_is_held_on_postgres():
    sent = []
    fake = type("Db", (), {"execute": lambda self, stmt: sent.append(str(stmt.compile(dialect=postgresql.dialect())))})
    REAL_LOCK(fake(), 3, ORG)
    assert "FOR NO KEY UPDATE" in sent[0] and "employees.organisation_id" in sent[0]


REAL_LOCK = repository.lock_employee
