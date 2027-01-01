"""What the M3 milestone check found in running workflows (M3_FINDINGS.md: B2,
B5, C1, C3, C5 to C7, E4, E7). Over HTTP and through the engine, on the SQLite
of workflow_world.py. C2 and E6 are in test_workflow_fixes_log_m3.py."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import db as database
from config import FormsEnv
from modules.notifications import templates
from modules.notifications.model import NotificationDelivery
from modules.subscriptions import policy
from modules.workflow_tasks import repository
from modules.workflows import repository as workflows_repo
from modules.workflows.model import WorkflowInstance
from tests.test_sender_leaks_e37 import desk, events, history, names_in, sql, views  # noqa: F401
from tests.test_task_files_e37 import desk as files_desk, opens  # noqa: F401  (a fixture)
from tests.test_workflow_deadlines_e36 import (  # noqa: F401  (channels is a fixture)
    HEAD, anonymous, channels, did, entry, in_unit, said, tick, within,
)
from tests.test_workflow_fixes_log_m3 import Rows, branching
from tests.test_workflow_tasks_e35 import (  # noqa: F401  (office is a fixture)
    A, HOLDS_HR, HR, KEY, R, WORDS, approval, asks, call, decide, failure, inbox, make_anonymous, office, reassign,
    refused, returned, someone, start, tasks, world,
)
from tests.workflow_world import ORG, OTHER, SECRET, document, node, straight

SENDER, SUBJECT = 2, 6
LATER = "Everest"  # a comment of an approval that didn't reject
MOMENT = "2026-12-28T00:00:0"  # since when senders are told why


def on(world):  # noqa: F811
    world.later(minutes=1)
    world.run()


def about(world, employee_id):  # noqa: F811
    world.submission.subject_employee_id = employee_id
    sql(world, f"UPDATE submissions SET subject_employee_id = {employee_id} WHERE id = 500")


# --- B2: why it was rejected -----------------------------------------------------------


def test_the_sender_is_told_why_and_the_channel_only_that(channels, office):  # noqa: F811
    every = ["in_app", "email", "sms", "slack", "teams"]
    office.publish(document(
        approval(someone(3), id="first"), approval(someone(4)), node("ok", "end", outcome=A),
        node("no", "end", outcome=R, channels=every),
        links=[("t", "next", "first"), ("first", "approved", "ask"), ("first", "rejected", "no"),
               ("ask", "approved", "ok"), ("ask", "rejected", "no")],
    ))
    office.event()
    office.run()
    decide(office, 3, 1, A, comment=LATER)
    on(office)
    before = len(channels())
    decide(office, 4, 2, R, comment=WORDS)
    on(office)
    assert office.instance.outcome == R and said(office)[-1] == (SENDER, "rejected_because", "/submissions/mine")
    assert channels()[before:] == [
        ("email", SENDER, "rejected_because", "/submissions/mine"), ("sms", SENDER, "rejected_because", "/submissions/mine"),
        ("slack", None, "rejected", None), ("teams", None, "rejected", None),
    ]
    for row in [office.told[-1], *office.rows(NotificationDelivery)[before:]]:
        personal = row.template == "workflow.rejected_because"
        assert row.params.get("reason") == (WORDS if personal else None) and row.params["submission_id"] == 500
        assert LATER not in str(row.params)
        for locale in ("en", "ar"):
            assert (WORDS in templates.render(row.template, row.params, locale).body) == personal


def test_without_a_comment_or_a_rejecting_approval_there_is_no_reason(office):  # noqa: F811
    start(office, asks(approval()))
    decide(office, 3, 1, R)
    on(office)
    assert said(office)[-1] == (SENDER, "rejected", "/submissions/mine") and "reason" not in office.told[-1].params
    assert repository.rejection_reason({"a": {"outcome": A, "comment": LATER, "at": "2"}, "b": {"outcome": "done"}}) is None
    assert repository.rejection_reason({
        "a": {"outcome": R, "comment": "old", "at": f"{MOMENT}1Z"}, "b": {"outcome": R, "comment": WORDS, "at": f"{MOMENT}2Z"},
        "c": {"outcome": A, "comment": LATER, "at": f"{MOMENT}3Z"},
    }) == WORDS
    assert repository.rejection_reason(None) is None


@pytest.fixture
def before_senders_read(office, monkeypatch):  # noqa: F811
    """The world's clock is before the moment senders are told why."""
    monkeypatch.setattr(FormsEnv, "SENDER_READS_REASONS_FROM", office.now + timedelta(hours=1))
    return office


@pytest.mark.parametrize("later, told", [(0, False), (2, True)])
def test_what_was_written_for_colleagues_is_not_sent_to_the_sender(before_senders_read, later, told):
    """By when it was decided, also when the workflow ends after the moment."""
    world = before_senders_read  # noqa: F811
    start(world, asks(approval()))
    world.later(hours=later)
    decide(world, 3, 1, R, comment=WORDS)
    world.later(hours=3)
    world.run()
    assert world.instance.outcome == R
    assert said(world)[-1] == (SENDER, "rejected_because" if told else "rejected", "/submissions/mine")
    assert (WORDS in str([m.params for m in world.told])) == told
    db = Rows([ran(R, comment=WORDS)])
    db.rows[0].decisions = world.instance.decisions
    assert repository.sender_decisions(db, ORG, [500])[500] == repository.SenderDecision(
        R, WORDS if told else None, db.rows[0].finished_at)


@pytest.mark.parametrize("known", [True, False])
def test_nor_shown_in_a_task_of_theirs_unless_it_came_back_to_them(before_senders_read, known):
    world = before_senders_read  # noqa: F811
    if not known:
        anonymous(world, SENDER)
    world.publish(document(
        approval(someone(3)), node("todo", "task", assignees=[someone(SENDER)]), node("ok", "end", outcome=A),
        links=[("t", "next", "ask"), ("ask", "approved", "ok"), ("ask", "rejected", "todo"), ("todo", "next", "ok")],
    ))
    world.event()
    world.run()
    decide(world, 3, 1, R, comment=WORDS)
    on(world)
    past = call(world, SENDER, "GET", "/2/history")
    assert past.status_code == 200 and past.json()[0]["outcome"] == R and WORDS not in past.text


def test_why_it_came_back_was_always_theirs_to_read(before_senders_read):
    task = returned(before_senders_read)
    assert WORDS in call(before_senders_read, SENDER, "GET", f"/{task.id}/history").text


def test_nobody_is_told_why_on_an_anonymous_response(office):  # noqa: F811
    start(office, asks(approval()))
    make_anonymous(office)
    told = len(office.told)
    decide(office, 3, 1, R, comment=WORDS)
    on(office)
    assert office.instance.outcome == R and len(office.told) == told


def test_a_long_reason_never_costs_the_link():
    text = templates.short_text(templates.Text("Title", "x" * 2000), link="https://app/submissions/mine")
    assert len(text) == 900 and text.endswith("x\nhttps://app/submissions/mine")
    assert templates.short_text(templates.Text("Title", "Body"), link=None) == "Title\nBody"


def ran(outcome, day=1, comment=WORDS, status="completed", id=500):
    said_ = (R, comment) if outcome == R else (A, LATER)
    return SimpleNamespace(
        submission_id=id, status=status, outcome=outcome,
        decisions={"ask": {"outcome": said_[0], "comment": said_[1], "at": f"{MOMENT}0Z"}},
        finished_at=datetime(2026, 12, day, tzinfo=timezone.utc) if outcome else None,
    )


@pytest.mark.parametrize("runs, expected", [
    ([ran(A)], (A, None, 1)), ([ran(R)], (R, WORDS, 1)), ([ran(None, status="waiting")], ("pending", None, None)),
    # several workflows: pending, then rejected, then approved
    ([ran(R, 1), ran(A, 2)], (R, WORDS, 1)), ([ran(A, 1), ran(R, 2)], (R, WORDS, 2)),
    ([ran(R, 1, "old"), ran(R, 2)], (R, WORDS, 2)), ([ran(R), ran(None, status="running")], ("pending", None, None)),
])
def test_what_came_of_a_response(runs, expected):
    db = Rows([*runs, ran(A, 3, id=501)])
    found = repository.sender_decisions(db, ORG, [500, 501, 502, 500])
    assert set(found) == {500, 501} and len(db.asked) == 1
    one = found[500]
    assert (one.status, one.reason, one.decided_at and one.decided_at.day) == expected
    assert one.by_workflow_pending == (expected[0] == "pending")
    assert "workflow_instances.organisation_id = " in db.asked[0] and "'organisation_id_1': 10" in db.asked[0]
    # an unfinished one only of a workflow with an approval, a finished one only when its end answers the sender
    assert "workflow_versions.document @> " in db.asked[0] and "{'nodes': [{'type': 'approval'}]}" in db.asked[0]
    assert "['running', 'waiting']" in db.asked[0] and "['approved', 'rejected']" in db.asked[0]


def test_no_responses_ask_nothing():
    db = Rows()
    assert repository.sender_decisions(db, ORG, []) == {} and db.asked == []


# --- B5, E7: whose turn it is ------------------------------------------------------------


def queue(world, *rows):  # noqa: F811
    """Due instances, as (organisation, minutes it has waited)."""
    world.add([
        WorkflowInstance(
            organisation_id=organisation_id, workflow_id=i, version_id=1, submission_id=i, current_node_id="t",
            available_at=world.now - timedelta(minutes=waited),
        )
        for i, (organisation_id, waited) in enumerate(rows, 1)
    ])


def due_now(world, limit=100):  # noqa: F811
    with database.system_session() as db:
        found = workflows_repo.due_instances(db, now=world.now, limit=limit)
        return found, workflows_repo.due_depth(db, now=world.now)[0]


def test_a_backlog_leaves_the_others_their_turn(world):  # noqa: F811
    queue(world, (ORG, 50), (ORG, 40), (ORG, 30), (OTHER, 5), (30, 9), (OTHER, 1))
    assert due_now(world)[0] == [(1, ORG), (5, 30), (4, OTHER), (2, ORG), (6, OTHER), (3, ORG)]
    assert due_now(world, limit=3) == ([(1, ORG), (5, 30), (4, OTHER)], 6)
    assert due_now(world, limit=1)[0] == [(1, ORG)]


@pytest.mark.parametrize("days, works", [(None, True), (1, True), (0, True), (-1, False)])
def test_an_ended_subscription_waits_and_goes_on_after_renewal(world, days, works):  # noqa: F811
    queue(world, (ORG, 5), (OTHER, 4))
    end = None if days is None else world.now.date() + timedelta(days=days)
    sql(world, f"INSERT INTO organisations VALUES ({ORG}, {'NULL' if end is None else repr(end.isoformat())})")
    assert policy.is_expired(end, on=world.now.date()) is not works
    assert due_now(world) == ([*([(1, ORG)] if works else []), (2, OTHER)], 1 + works)
    sql(world, "UPDATE organisations SET subscription_end = '2030-01-01'")
    assert due_now(world)[1] == 2


def test_no_reminder_or_escalation_after_the_subscription_ended(office):  # noqa: F811
    start(office, asks(approval(someone(4), deadline=within(escalation=HEAD))))
    sql(office, f"INSERT INTO organisations VALUES ({ORG}, '2026-12-23')")
    office.later(hours=9)
    assert tick(office) == did() and len(office.told) == 1
    with database.system_session() as db:
        assert repository.due_timers_depth(db, now=office.now) == (0, None)
    sql(office, "UPDATE organisations SET subscription_end = '2027-12-23'")
    assert tick(office) == did(overdue=1) and tasks(office)[0].assignee_id == 3


def test_deadlines_take_turns_too(office):  # noqa: F811
    start(office, asks(approval(deadline=within(remind=None))))
    office.respond(501)
    office.event(id=78, submission=501)
    on(office)
    sql(office, "INSERT INTO workflow_instances (id, organisation_id, workflow_id, version_id, status, round, "
                f"current_node_id) VALUES (9, {OTHER}, 9, 9, 'waiting', 1, 'ask')")
    sql(office, "INSERT INTO workflow_tasks (organisation_id, instance_id, node_id, round, position, kind, timer_at) "
                f"SELECT {OTHER}, 9, 'ask', 1, 0, 'approval', max(timer_at) FROM workflow_tasks")
    office.later(hours=10)
    with database.system_session() as db:
        assert repository.due_timers(db, now=office.now, limit=2) == [(1, ORG), (9, OTHER)]
        assert repository.due_timers(db, now=office.now, limit=9) == [(1, ORG), (9, OTHER), (2, ORG)]


# --- C1: the sender, given a later task ---------------------------------------------------


@pytest.mark.parametrize("rule, known", [
    ({"kind": "requester"}, True), (someone(SENDER), True), ({**HOLDS_HR, "unit_id": 40}, True),
    (someone(SENDER), False), ({**HOLDS_HR, "unit_id": 40}, False),
])
def test_the_sender_reads_only_why_it_was_rejected_in_any_task(office, rule, known):  # noqa: F811
    office.people[SENDER].role_id = HR
    if not known:
        anonymous(office, SENDER)
    office.publish(document(
        node("c", "condition", branches=[{"id": "long", "label": "Too long", "when": {">": [{"var": "fields.days"}, 3]}}]),
        approval(someone(4), id="first"), approval(someone(3)), node("todo", "task", assignees=[rule]),
        node("ok", "end", outcome=A),
        links=[("t", "next", "c"), ("c", "long", "first"), ("c", "default", "ok"), ("first", "approved", "ask"),
               ("first", "rejected", "ok"), ("ask", "approved", "ok"), ("ask", "rejected", "todo"), ("todo", "next", "ok")],
    ))
    office.event()
    office.run()
    for who, task, vote, words in ((4, 1, A, LATER), (3, 2, R, WORDS)):
        assert decide(office, who, task, vote, comment=words).status_code == 200
        on(office)
    assert inbox(office, SENDER) == [3]
    if rule["kind"] == "role":  # somebody else with the same task reads it as before
        assert "Too long" in call(office, 7, "GET", "/3").text and LATER in call(office, 7, "GET", "/3/history").text
    read, past = call(office, SENDER, "GET", "/3"), call(office, SENDER, "GET", "/3/history")
    assert read.json()["why"]["conditions"] == [] and read.json()["request"]["answers"]
    assert [h["comment"] for h in past.json()] == [None, WORDS, None] and LATER not in past.text
    # what they write themselves they can read
    done = decide(office, SENDER, 3, "done", comment="Mine")
    assert done.status_code == 200 and "Too long" not in done.text
    assert [h["comment"] for h in call(office, SENDER, "GET", "/3/history").json()] == [None, WORDS, "Mine"]


def test_a_vote_that_did_not_reject_it_is_no_reason(office):  # noqa: F811
    office.publish(document(
        approval(someone(3), someone(4), someone(6), mode="majority"), node("todo", "task", assignees=[{"kind": "requester"}]),
        node("ok", "end", outcome=A),
        links=[("t", "next", "ask"), ("ask", "approved", "todo"), ("ask", "rejected", "ok"), ("todo", "next", "ok")],
    ))
    office.event()
    office.run()
    for who, task, vote in ((3, 1, R), (4, 2, A), (6, 3, A)):
        decide(office, who, task, vote, comment=WORDS)
    on(office)
    past = call(office, SENDER, "GET", "/4/history")
    assert past.status_code == 200 and WORDS not in past.text


# --- C3: who it is about ---------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["approval", "task"])
def test_who_it_is_about_is_never_asked(office, kind):  # noqa: F811
    about(office, SUBJECT)
    rules = [someone(SUBJECT), HOLDS_HR]
    doc = asks(approval(*rules)) if kind == "approval" else straight(node("ask", "task", assignees=rules))
    [task] = start(office, doc)
    assert task.role_id == HR and office.log("workflow.step")[0].data["missing"] == [
        {"rule": 0, "kind": "employee", "reason": "about_them"}]
    # nor told, shown, or able to take it
    assert [who for who, *_ in said(office)] == [7] and (inbox(office, SUBJECT), inbox(office, 7)) == ([], [1])
    page = call(office, SUBJECT, "GET").json()
    assert (page["items"], page["total"]) == ([], 0)
    for method, path, body in (
        ("GET", "", None), ("GET", "/history", None), ("POST", "/claim", None),
        ("POST", "/decide", {"outcome": A if kind == "approval" else "done", "decision_key": KEY}),
    ):
        refused(call(office, SUBJECT, method, f"/1{path}", body), 404, "not_found")
    assert call(office, 7, "POST", "/1/claim").status_code == 200


@pytest.mark.parametrize("mode", ["all", "majority"])
def test_each_vote_but_theirs(office, mode):  # noqa: F811
    about(office, SUBJECT)
    assert [t.assignee_id for t in start(office, asks(approval(HOLDS_HR, mode=mode)))] == [7]


def test_with_nobody_else_the_step_fails_and_says_why(office):  # noqa: F811
    about(office, 3)
    assert start(office, asks(approval())) == []
    assert failure(office)["missing"] == [{"rule": 0, "kind": "manager", "reason": "about_them"}]


def test_what_is_meant_for_the_sender_stays_theirs_when_it_is_about_them(office):  # noqa: F811
    about(office, SENDER)
    [task] = start(office, straight(node("ask", "task", assignees=[{"kind": "requester"}])))
    assert task.assignee_id == SENDER and decide(office, SENDER, 1, "done").status_code == 200


def test_a_self_assessment_comes_back_to_be_changed(office):  # noqa: F811
    about(office, SENDER)
    task = returned(office)
    assert (task.kind, task.assignee_id) == ("revision", SENDER) and inbox(office, SENDER) == [task.id]


def test_it_cannot_be_given_to_who_it_is_about(office):  # noqa: F811
    about(office, SUBJECT)
    start(office, asks(approval(someone(4))))
    # nobody can be chosen by who can't read the response: see test_subject_leaks_m3.py
    refused(reassign(office, 1, SUBJECT), 409, "not_reassignable")
    office.form.created_by = 8
    refused(reassign(office, 1, SUBJECT), 422, "assignee_is_subject")
    make_anonymous(office)
    refused(reassign(office, 1, SUBJECT), 422, "assignee_is_subject")
    assert tasks(office)[0].assignee_id == 4


# --- C5: whom the sender's own place led to -----------------------------------------------------


@pytest.mark.parametrize("rule, who", [({"kind": "manager"}, 3), ({"kind": "unit_head"}, 3), (HOLDS_HR, 7)])
def test_who_was_found_by_the_sender_is_not_named_once_it_is_anonymous(desk, rule, who):  # noqa: F811
    [task] = start(desk, asks(approval(rule)))
    decide(desk, who, task.id)
    assert who in names_in(views(desk, task)) and events(desk, f"?actor_id={who}") != []
    make_anonymous(desk)
    assert names_in(views(desk, task)) == set() and f"P{who}" not in str(views(desk, task))
    for items in (events(desk), history(desk)):
        [found] = [e for e in items if e["action"] == "workflow.task_decided"]
        assert (found["actor_id"], found["ip"], found["correlation_id"]) == (None, None, None)
    assert events(desk, f"?actor_id={who}") == []
    # but to themselves
    assert call(desk, who, "GET", f"/{task.id}").json()["assignee"]["id"] == who
    [mine] = call(desk, who, "GET", f"/{task.id}/history").json()
    assert mine["assignee"]["id"] == mine["decided_by"]["id"] == who


def test_nor_the_head_a_deadline_gave_it_to_nor_whom_an_admin_chooses(desk):  # noqa: F811
    [task] = start(desk, asks(approval(someone(4), deadline=within(escalation=HEAD))))
    desk.later(hours=9)
    tick(desk)
    assert 3 in names_in(views(desk, task))
    make_anonymous(desk)
    assert names_in(views(desk, task)) == set()
    assert reassign(desk, task.id, 6).status_code == 200
    one, listed, past = views(desk, task)
    assert names_in((one, listed, past)) == set() and one["why"]["reassigned"] == []
    assert "P3" not in str((one, listed, past)) and "P6" not in str((one, listed, past))
    assert call(desk, 6, "GET", f"/{task.id}").json()["assignee"]["id"] == 6  # who has it knows


def test_reassigning_does_not_say_who_has_a_hidden_one(office):  # noqa: F811
    [task] = start(office, asks(approval()))
    make_anonymous(office)
    # to who has it (3) or to anyone else: the same answer
    for target in (3, 4):
        answer = reassign(office, task.id, target)
        assert answer.status_code == 200 and answer.json()["assignee"] is None and "P3" not in answer.text
        assert tasks(office)[0].assignee_id == target


@pytest.mark.parametrize("mode, status", [("any", 200), ("all", 409)])
def test_a_second_vote_is_neither_given_nor_told_of(office, mode, status):  # noqa: F811
    _, second = start(office, asks(approval({"kind": "manager"}, someone(4), mode=mode)))
    make_anonymous(office)
    for target in (3, 6):
        answer = reassign(office, second.id, target)
        assert answer.status_code == status, answer.text


def test_with_a_sender_the_workflow_never_knew_the_names_stay(desk):  # noqa: F811
    anonymous(desk, SENDER)
    sql(desk, "UPDATE submissions SET user_id = NULL, respondent_key = 'k' WHERE id = 500")
    [task] = start(desk, asks(approval({**HOLDS_HR, "unit_id": 40})))
    decide(desk, 7, task.id)
    assert names_in(views(desk, task)) == {7}
    assert [e["actor_id"] for e in events(desk, "?actor_id=7")] == [7]


# --- C6: after the end -----------------------------------------------------------------------------


@pytest.mark.parametrize("end", ["completed", "failed"])
def test_after_the_end_only_ones_own_decision_is_left(office, end):  # noqa: F811
    start(office, branching(approval(someone(3), someone(4), mode="all")))
    decide(office, 3, 1, A, comment=WORDS)
    running = call(office, 3, "GET", "/1")
    assert SECRET in running.text and running.json()["why"]["conditions"]
    decide(office, 4, 2, A, comment=LATER)
    assert LATER in call(office, 3, "GET", "/1/history").text
    if end == "completed":
        on(office)
    else:
        office.change(status="failed")
    assert office.instance.status == end
    read, past = call(office, 3, "GET", "/1"), call(office, 3, "GET", "/1/history")
    assert (read.json()["outcome"], read.json()["comment"], read.json()["request"]) == (A, WORDS, None)
    assert read.json()["why"]["conditions"] == [] and SECRET not in read.text
    assert [h["comment"] for h in past.json()] == [WORDS, None]
    assert inbox(office, 3, "?status=done") == [1]
    # the same decision sent again is no way round it
    again = decide(office, 3, 1, A)
    assert again.status_code == 200 and SECRET not in again.text
    # who made the form reviews its responses, but what others wrote is on no page of theirs
    office.form.created_by = 3
    read, past = call(office, 3, "GET", "/1"), call(office, 3, "GET", "/1/history")
    assert SECRET in read.text and read.json()["why"]["conditions"]
    assert [h["comment"] for h in past.json()] == [WORDS, None]


def test_the_files_go_with_the_answers(files_desk):  # noqa: F811
    start(files_desk, asks(approval()))
    decide(files_desk, 3, 1)
    assert opens(files_desk, 3)
    on(files_desk)
    assert files_desk.instance.status == "completed" and not opens(files_desk, 3)
    files_desk.form.created_by = 3
    assert opens(files_desk, 3)


def test_a_sender_cannot_give_themselves_the_task_for_being_the_sender(office):  # noqa: F811
    """Their name on it would say who sent an anonymous response."""
    answers = []
    for sender in (8, 7):  # a reviewer of another unit, 8, and somebody else
        anonymous(office, sender)
        if not tasks(office):
            start(office, straight(node("ask", "task", assignees=[someone(3)])))
        answers.append(reassign(office, 1, 8, permissions=("workflows:publish", "submissions:read"), units=(50,)))
    for answer in answers:
        refused(answer, 403, "reassign_to_self")


# --- C7: whom one may choose --------------------------------------------------------------------------


@pytest.mark.parametrize("units, target, allowed", [
    ((50,), 4, True), ((40,), 4, False), ((), 4, False), ((40, 50), 90, False),
])
def test_only_somebody_the_picker_shows_can_be_given_a_task(office, units, target, allowed):  # noqa: F811
    start(office, asks(approval()))
    answer = reassign(office, 1, target, units=units)
    if allowed:
        assert answer.status_code == 200 and answer.json()["request"] is None and SECRET not in answer.text
        return
    refused(answer, 422, "assignee_invalid")
    assert answer.json() == reassign(office, 1, 777, units=units).json() and "P4" not in answer.text
    assert tasks(office)[0].assignee_id == 3 and office.log("workflow.task_reassigned") == []


def test_who_has_it_now_is_not_confirmed_either(office):  # noqa: F811
    start(office, asks(approval(someone(4))))
    refused(reassign(office, 1, 4, units=(40,)), 422, "assignee_invalid")


def test_who_edits_employees_picks_anyone(office):  # noqa: F811
    start(office, asks(approval()))
    assert reassign(office, 1, 4, permissions=("workflows:publish", "employees:update"), units=()).status_code == 200


# --- E4: up to the next head -------------------------------------------------------------------------------


def set_head(id):
    return lambda w: setattr(w.units[40], "head_employee_id", id)


@pytest.mark.parametrize("change, asked", [
    (None, 3), (set_head(None), 7), (set_head(5), 7), (set_head(SENDER), 7), (lambda w: about(w, 3), 7),
], ids=["asked already", "none", "inactive", "the sender", "the subject"])
@pytest.mark.parametrize("kind", ["approval", "task"])
def test_an_escalation_goes_up_until_a_head_can_take_it(office, change, asked, kind):  # noqa: F811
    office.units[40].parent_unit_id, office.units[50].head_employee_id = 50, 4
    if change:
        change(office)
    late = within(escalation=HEAD, remind=None)
    start(office, asks(approval(someone(asked), deadline=late)) if kind == "approval" else straight(
        node("ask", "task", assignees=[someone(asked)], deadline=late)))
    office.later(hours=8)
    assert tick(office) == did(overdue=1)
    assert tasks(office)[0].assignee_id == 4 and said(office)[-1][:2] == (4, "escalated_to_you")


def test_it_stops_at_the_top_and_in_a_circle(office):  # noqa: F811
    office.units[40].parent_unit_id, office.units[50].parent_unit_id = 50, 40  # 50's head is deactivated
    start(office, asks(approval(someone(3), deadline=within(escalation=HEAD, remind=None))))
    office.later(hours=8)
    assert tick(office) == did(overdue=1)
    # the reason is the first head's
    assert entry(office, "deadline_passed")["reason"] == "already_asked" and tasks(office)[0].assignee_id == 3


def test_it_never_goes_up_into_another_organisation(office):  # noqa: F811
    office.units[40].parent_unit_id = 60
    start(office, asks(approval(someone(3), deadline=within(escalation=HEAD, remind=None))))
    office.later(hours=8)
    assert tick(office) == did(overdue=1) and tasks(office)[0].assignee_id == 3


def test_no_head_takes_an_anonymous_approval_however_high(office):  # noqa: F811
    office.units[40].parent_unit_id, office.units[50].head_employee_id = 50, 4
    anonymous(office, 4)
    start(office, asks(approval(someone(3), deadline=within(escalation=in_unit(40), remind=None))))
    office.later(hours=8)
    tick(office)
    assert entry(office, "deadline_passed")["reason"] == "anonymous_response" and tasks(office)[0].assignee_id == 3
