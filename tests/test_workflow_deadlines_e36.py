"""E3.6: deadlines (T3.6.3), the job that watches them (T3.6.4, deadlines.py)
and what a workflow tells people by itself (T3.6.5, T3.6.6, messages.py). On
the SQLite of workflow_world.py: rows are really saved and rolled back, so a
test can kill the job half way and look at what is left."""

from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest
from loguru import logger
from sqlalchemy.dialects import postgresql

import db as database
from common.db_scope import SYSTEM, organisation_of
from common.worker import registry
from config import WorkflowsEnv as Env
from modules.audit.model import AuditEvent
from modules.auth.dto import EmployeePrincipal
from modules.calendars.model import BusinessCalendar
from modules.events.model import OutboxEvent
from modules.forms.model import FormField
from modules.notifications import service as notifications
from modules.notifications import templates
from modules.notifications.model import NotificationDelivery
from modules.retention import repository as retention_repo
from modules.submissions import repository as subs_repo
from modules.submissions import service as submissions_service
from modules.workflow_tasks import repository as tasks_repo
from modules.workflow_tasks.model import WorkflowTask
from modules.workflows import deadlines, engine, returns
from modules.workflows import repository as workflows_repo
from modules.workflows import service as workflows_service
from modules.workflows.document import WorkflowDocument
from tests.conftest import republish
from tests.test_workflow_tasks_e35 import (
    A, HOLDS_HR, HR, KEY, R, WORDS, anonymise, approval, asks, call, decide, office, reassign,  # noqa: F401
    refused, someone, start, tasks,
)
from tests.workflow_world import (
    ORG, OTHER, SECRET, Killed, document, node, tell, world,  # noqa: F401  (a fixture)
)

COUNTS = {"reminded": 0, "overdue": 0, "skipped": 0, "failed": 0, "broken": 0}
HEAD = {"kind": "reassign"}  # of the requester's unit: 3


def did(**counts):
    return {**COUNTS, **counts}


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


def within(amount=8, unit="hours", clock="calendar", remind=75, escalation=None):
    return {"amount": amount, "unit": unit, "clock": clock, "remind_at_percent": remind, "escalation": escalation}


def tick(world):
    """One run of the job, by a worker of its own."""
    with database.system_session() as db:
        due = deadlines.due(db)
    return deadlines.run(due)


def times(task):
    return task.due_at, task.timer_at


def said(world, *, since=0):
    """The bell's messages, as (who, which, link)."""
    return [(m.recipient_id, m.template.removeprefix("workflow."), m.link) for m in world.told[since:]]


def entry(world, action):
    [one] = world.log(f"workflow.{action}")
    assert (one.actor_id, one.data["source"], one.data["node"]) == (None, "engine", "ask")
    return one.data


@pytest.fixture
def channels(office, monkeypatch):
    """Every channel on, and everyone with an address."""
    for channel in ("EMAIL", "SMS", "WHATSAPP", "SLACK", "TEAMS"):
        monkeypatch.setenv(f"{channel}_PROVIDERS", "log")
    for name in ("slack_destination", "teams_destination"):
        monkeypatch.setattr(notifications, name, lambda db, organisation_id: f"https://hook/{organisation_id}")
    for person in office.people.values():
        person.email, person.phone = f"p{person.id}@acme.com", f"+2010{person.id:07}"
    return lambda: [
        (d.channel, d.recipient_id, d.template.removeprefix("workflow."), d.link)
        for d in office.rows(NotificationDelivery)
    ]


# --- the clock of a task ---


@pytest.mark.parametrize("deadline, due, timer", [
    # Thursday 24 December, 11:00 in Cairo, whose weekend is Friday and Saturday
    (within(), at(24, 17), at(24, 15)),
    (within(remind=None), at(24, 17), at(24, 17)),
    (within(3, "days", remind=50), at(27, 9), at(25, 21)),
    (within(clock="business"), at(27, 9), at(24, 15)),
    (within(1, "days", "business"), at(27, 9), at(24, 15)),
    (within(1, "days", "business", remind=None), at(27, 9), at(27, 9)),
    # too short for a reminder in whole minutes
    (within(1, "minutes", "business"), at(24, 9, 1), at(24, 9, 1)),
])
def test_a_task_that_opens_gets_its_times(office, deadline, due, timer):
    [task] = start(office, asks(approval(deadline=deadline)))
    assert times(task) == (due, timer)
    assert (task.reminded_at, task.overdue_at) == (None, None)
    [shown] = call(office, 3, "GET").json()["items"]
    [past] = call(office, 3, "GET", f"/{task.id}/history").json()
    for read in (shown, past, call(office, 3, "GET", f"/{task.id}").json()):
        assert datetime.fromisoformat(read["due_at"]) == due and read["overdue_at"] is None


def test_the_organisations_own_calendar_counts(office):
    office.add([BusinessCalendar(
        organisation_id=ORG, timezone="Asia/Riyadh", weekend_days=[5, 6], work_start=time(8), work_end=time(16),
        holidays=[{"date": "2026-12-27", "name": "Founders"}],
    )])
    [task] = start(office, asks(approval(deadline=within(clock="business"))))
    # 12:00 in Riyadh: four hours are left today, and the others on Monday
    assert times(task) == (at(28, 9), at(28, 7))
    assert office.told[0].params["due"] == "2026-12-28 12:00"


def test_everyone_asked_together_has_the_same_times(office):
    votes = start(office, asks(approval(someone(3), someone(4), HOLDS_HR, mode="all", deadline=within())))
    assert [t.assignee_id for t in votes] == [3, 4, 6, 7] and len({times(t) for t in votes}) == 1


def test_without_a_deadline_there_is_no_timer(office):
    [task] = start(office, asks(approval()))
    assert times(task) == (None, None)
    office.later(days=99)
    assert tick(office) == COUNTS


def test_in_turn_the_clock_starts_with_the_turn(office):
    first, second = start(office, asks(approval(someone(3), someone(4), mode="sequential", deadline=within())))
    assert times(first) == (at(24, 17), at(24, 15)) and times(second) == (None, None)
    office.later(hours=2)
    decide(office, 3, first.id)
    office.run()
    assert times(tasks(office)[1]) == (at(24, 19), at(24, 17))


def test_a_returned_response_has_no_deadline(office):
    [task] = start(office, asks(approval(on_reject="return", deadline=within())))
    decide(office, 3, task.id, R)
    office.run()
    back = tasks(office)[-1]
    assert back.kind == "revision" and times(back) == (None, None)


def test_giving_a_task_to_someone_else_keeps_its_deadline(office):
    [task] = start(office, asks(approval(deadline=within())))
    office.later(hours=1)
    assert reassign(office, task.id, 4).json()["due_at"].startswith("2026-12-24T17:00")
    assert times(tasks(office)[0]) == times(task)


def test_a_deadline_the_calendar_never_reaches_stops_the_workflow(office):
    office.add([BusinessCalendar(
        organisation_id=ORG, timezone="Africa/Cairo", weekend_days=[1, 2, 3, 4, 5, 6, 7], work_start=time(9),
        work_end=time(17), holidays=[],
    )])
    assert start(office, asks(approval(deadline=within(clock="business")))) == []
    assert office.instance.error == "deadline_unreachable"


# --- the reminder ---


def test_one_reminder_goes_to_those_who_still_have_to_act(office):
    votes = start(office, asks(approval(someone(3), someone(4), someone(6), mode="all", deadline=within())))
    decide(office, 3, votes[0].id)
    office.later(hours=6, seconds=-1)
    assert tick(office) == COUNTS
    office.later(seconds=1)
    before = len(office.told)
    assert tick(office) == did(reminded=1)
    assert said(office, since=before) == [(4, "reminder", f"/tasks/{votes[1].id}"), (6, "reminder", f"/tasks/{votes[2].id}")]
    done, *waiting = tasks(office)
    assert done.reminded_at is None
    assert all((t.reminded_at, t.timer_at, t.overdue_at) == (office.now, at(24, 17), None) for t in waiting)
    log = entry(office, "deadline_reminded")
    assert (log["tasks"], log["recipients"]) == (2, 2)
    assert tick(office) == COUNTS and office.emitted == []


def test_after_the_reminder_comes_the_deadline(office):
    [task] = start(office, asks(approval(deadline=within())))
    office.later(hours=6)
    assert tick(office) == did(reminded=1)
    office.later(hours=2)
    assert tick(office) == did(overdue=1)
    office.later(days=9)
    assert tick(office) == COUNTS
    assert [what for _, what, _ in said(office)] == ["approval_due", "reminder", "overdue"]


def test_a_worker_down_past_both_sends_no_late_reminder(office):
    [task] = start(office, asks(approval(deadline=within())))
    office.later(days=2)
    assert tick(office) == did(overdue=1)
    assert said(office)[1:] == [(3, "overdue", f"/tasks/{task.id}")]
    [late] = tasks(office)
    assert (late.reminded_at, late.overdue_at, late.timer_at) == (None, office.now, None)
    assert office.log("workflow.deadline_reminded") == []
    read = call(office, 3, "GET", f"/{task.id}").json()
    assert datetime.fromisoformat(read["overdue_at"]) == office.now
    # late is not lost
    assert decide(office, 3, task.id).status_code == 200


# --- the deadline ---


def late(world, step):
    """The step, asked and then overdue; the messages of the deadline only."""
    start(world, asks(step))
    before = len(world.told)
    world.later(hours=8)
    assert tick(world) == did(overdue=1)
    return said(world, since=before)


def test_sla_breached_is_emitted_once_with_ids_only(office):
    late(office, approval(someone(3), someone(4), mode="all", deadline=within()))
    assert tick(office) == COUNTS
    [event] = [e for e in office.rows(OutboxEvent) if e.event_type == "sla.breached"]
    assert (event.aggregate_type, event.aggregate_id, event.organisation_id) == ("workflow_instance", 1, ORG)
    assert event.payload == {
        "workflow_id": 1, "submission_id": 500, "node_id": "ask", "task_ids": [1, 2],
        "due_at": "2026-12-24T17:00:00+00:00",
    }
    log = entry(office, "deadline_passed")
    assert (log["tasks"], log["recipients"]) == (2, 2) and "escalation" not in log


def test_in_turn_each_turn_has_a_breach_of_its_own(office):
    late(office, approval(someone(3), someone(4), mode="sequential", deadline=within()))
    assert [t.overdue_at is not None for t in tasks(office)] == [True, False]
    decide(office, 3, 1)
    office.run()
    office.later(hours=8)
    assert tick(office) == did(overdue=1)
    assert office.emitted == ["sla.breached"] * 2 and tasks(office)[1].overdue_at == office.now


def test_a_task_step_has_a_deadline_too(office):
    office.publish(document(
        node("todo", "task", assignees=[{"kind": "requester"}, HOLDS_HR], deadline=within(escalation=HEAD)),
        node("ok", "end"), links=[("t", "next", "todo"), ("todo", "next", "ok")],
    ))
    office.event()
    office.run()
    office.later(hours=8)
    assert tick(office) == did(overdue=1)
    assert said(office)[:3] == [(2, "task_due", "/tasks/1"), (6, "task_due", "/tasks/2"), (7, "task_due", "/tasks/2")]
    assert decide(office, 3, 1, "done").status_code == 200
    office.run()
    assert office.instance.status == "completed"


def test_an_escalation_tells_these_people_and_leaves_the_task(office):
    step = approval(deadline=within(escalation={"kind": "notify", "recipients": [{"kind": "manager", "levels": 2}, HOLDS_HR]}))
    # they weren't asked, so the link isn't a task of theirs
    # it isn't in their inbox, so there is nothing to link to
    assert late(office, step) == [(who, "escalated", None) for who in (4, 6, 7)]
    assert tasks(office)[0].assignee_id == 3
    log = entry(office, "deadline_passed")
    assert (log["escalation"], log["recipients"], log.get("reason")) == ("notify", 3, None)


def test_an_escalation_that_finds_nobody_tells_those_asked(office):
    step = approval(deadline=within(escalation={"kind": "notify", "recipients": [someone(5), someone(90)]}))
    assert late(office, step) == [(3, "overdue", "/tasks/1")]
    log = entry(office, "deadline_passed")
    assert (log["escalation"], log["reason"], log["recipients"]) == ("notify", "nobody_found", 1)


def test_the_head_of_the_unit_takes_it_over(office):
    assert late(office, approval(someone(4), deadline=within(escalation=HEAD))) == [(3, "escalated_to_you", "/tasks/1")]
    [task] = tasks(office)
    assert (task.assignee_id, task.status, task.due_at, task.timer_at) == (3, "open", at(24, 17), None)
    log = entry(office, "task_reassigned")
    assert (log["from_employee"], log["to_employee"], log["task_id"]) == (4, 3, 1)
    assert entry(office, "deadline_passed")["escalation"] == "reassign"
    refused(decide(office, 4, 1), 404, "not_found")
    [move] = call(office, 3, "GET", "/1").json()["why"]["reassigned"]
    assert (move["from_employee"]["id"], move["to_employee"]["id"], move["by"]) == (4, 3, None)
    assert tick(office) == COUNTS
    decide(office, 3, 1)
    office.run()
    assert office.instance.outcome == A


def test_of_several_who_could_decide_only_the_head_is_left(office):
    late(office, approval(someone(4), HOLDS_HR, deadline=within(escalation=HEAD)))
    first, second = tasks(office)
    assert (first.assignee_id, first.status, second.status) == (3, "open", "cancelled")
    assert entry(office, "deadline_passed")["cancelled"] == 1 and office.emitted == ["sla.breached"]
    decide(office, 3, first.id, R)
    office.run()
    assert (office.instance.outcome, office.instance.decisions["ask"]["by"]) == (R, 3)


def test_a_role_s_task_given_to_the_head_is_no_longer_the_role_s(office):
    late(office, approval(HOLDS_HR, deadline=within(escalation=HEAD)))
    [task] = tasks(office)
    assert (task.assignee_id, task.role_id, task.unit_id) == (3, None, None)
    refused(decide(office, 6, 1), 404, "not_found")


def test_in_turn_the_head_takes_only_the_turn_that_is_late(office):
    late(office, approval(someone(4), someone(6), mode="sequential", deadline=within(escalation=HEAD)))
    assert [(t.assignee_id, t.status) for t in tasks(office)] == [(3, "open"), (6, "pending")]
    for who, task in ((3, 1), (6, 2)):
        assert decide(office, who, task).status_code == 200
        office.run()
    assert office.instance.outcome == A


def in_unit(id):
    return {"kind": "reassign", "to": {"kind": "unit_head", "unit_id": id}}


@pytest.mark.parametrize("escalation, asked, change, reason", [
    (in_unit(50), 4, None, "inactive"),
    (in_unit(60), 4, None, "no_head"),  # another organisation's unit
    (HEAD, 4, lambda w: setattr(w.units[40], "head_employee_id", None), "no_head"),
    (HEAD, 4, lambda w: setattr(w.people[2], "unit_id", None), "no_unit"),
    (HEAD, 4, lambda w: setattr(w.units[40], "head_employee_id", 2), "own_request"),
    (HEAD, 4, lambda w: setattr(w.submissions[500], "subject_employee_id", 3), "about_them"),
    (HEAD, 3, None, "already_asked"),
])
def test_when_the_head_cannot_take_it_those_asked_are_told(office, escalation, asked, change, reason):
    if change:
        change(office)
    assert late(office, approval(someone(asked), deadline=within(escalation=escalation))) == [(asked, "overdue", "/tasks/1")]
    [task] = tasks(office)
    assert (task.assignee_id, task.status, task.timer_at) == (asked, "open", None) and "reassigned" not in task.trace
    log = entry(office, "deadline_passed")
    assert (log["escalation"], log["reason"], log["recipients"]) == ("reassign", reason, 1)
    assert office.log("workflow.task_reassigned") == [] and office.emitted == ["sla.breached"]


@pytest.mark.parametrize("order", [(3, 4), (4, 3)])
def test_a_head_who_voted_or_whose_turn_comes_does_not_get_a_second_one(office, order):
    start(office, asks(approval(*map(someone, order), mode="sequential", deadline=within(escalation=HEAD))))
    if order[0] == 3:
        decide(office, 3, 1)
        office.run()
    office.later(hours=8)
    assert tick(office) == did(overdue=1)
    assert entry(office, "deadline_passed")["reason"] == "already_asked"
    assert {t.assignee_id for t in tasks(office)} == {3, 4}


def test_after_retention_nobody_can_say_who_voted(office):
    start(office, asks(approval(someone(6), someone(4), mode="sequential", deadline=within(escalation=HEAD))))
    decide(office, 6, 1)
    office.run()
    anonymise(office)
    office.later(hours=8)
    assert tick(office) == did(overdue=1)
    assert entry(office, "deadline_passed")["reason"] == "votes_unknown"
    assert tasks(office)[1].assignee_id == 4


# --- one transaction ---


def test_it_reads_again_under_the_lock_what_the_queue_said(office):
    [task] = start(office, asks(approval(deadline=within(escalation=HEAD))))
    office.later(hours=8)
    with database.system_session() as db:
        due = deadlines.due(db)
    assert due == [(1, ORG)]
    assert decide(office, 3, task.id).status_code == 200  # it had the lock first
    assert deadlines.run(due) == did(skipped=1)
    office.run()
    assert deadlines.run(due) == did(skipped=1)
    assert office.instance.outcome == A and office.emitted == []
    assert [what for _, what, _ in said(office)] == ["approval_due", "approved"]


def test_two_workers_with_the_same_list_handle_it_once(office):
    start(office, asks(approval(someone(4), deadline=within(escalation=HEAD))))
    office.later(hours=8)
    with database.system_session() as db:
        due = deadlines.due(db)
    assert deadlines.run(due) == did(overdue=1) and deadlines.run(due) == did(skipped=1)
    assert office.emitted == ["sla.breached"] and len(office.told) == 2
    assert len(tasks(office)[0].trace["reassigned"]) == 1


@pytest.mark.parametrize("hours, counted", [(6, "reminded"), (8, "overdue")])
@pytest.mark.parametrize("dies", ["_pass", "_remind", "record", "messages", "commit"])
def test_a_worker_killed_half_way_loses_nothing_and_doubles_nothing(office, monkeypatch, hours, counted, dies):
    start(office, asks(approval(someone(4), HOLDS_HR, deadline=within(escalation=HEAD))))
    office.later(hours=hours)
    before = (tasks(office), office.told, office.log(), office.emitted)

    def after(real):
        def killed(*args, **kwargs):
            real(*args, **kwargs)
            raise Killed

        return killed

    with monkeypatch.context() as killing:
        if dies == "commit":
            real = database.organisation_session

            def before_commit(db):
                db.flush()
                raise Killed

            @contextmanager
            def opened(organisation_id):
                with real(organisation_id) as db:
                    db.commit = lambda: before_commit(db)
                    yield db

            killing.setattr(database, "organisation_session", opened)
        elif dies == "messages":
            killing.setattr(deadlines.messages, "_tell", after(deadlines.messages._tell))
        else:
            if dies in ("_pass", "_remind"):
                dies = "_pass" if hours == 8 else "_remind"
            killing.setattr(deadlines, dies, after(getattr(deadlines, dies)))
        with pytest.raises(Killed):
            tick(office)
    assert (tasks(office), office.told, office.log(), office.emitted) == before
    # as soon as another worker looks
    assert tick(office) == did(**{counted: 1})
    assert tick(office) == COUNTS
    assert len(office.log(f"workflow.deadline_{'passed' if hours == 8 else 'reminded'}")) == 1
    assert len(office.told) == len(before[1]) + (1 if hours == 8 else 3)  # the head, or all three
    assert office.emitted == (["sla.breached"] if hours == 8 else [])


def two(world, step):
    """Two instances of it, the second a minute behind."""
    world.respond(501)
    world.publish(asks(step))
    world.event()
    world.run()
    world.later(minutes=1)
    world.event(submission=501, id=78)
    world.run()


def test_one_that_fails_does_not_hold_up_the_others_and_is_tried_again(office, monkeypatch):
    two(office, approval(deadline=within()))
    office.later(hours=8)
    monkeypatch.setattr(Env, "WORKFLOWS_DEADLINE_BATCH_SIZE", 1)
    lines, real = [], deadlines._escalate

    def broken(step, *args):
        real(step, *args)
        step.db.flush()
        if step.instance.id == 1:
            raise ValueError(f"about {SECRET}")

    sink = logger.add(lines.append, format="{message}")
    with monkeypatch.context() as failing:
        failing.setattr(deadlines, "_escalate", broken)
        assert tick(office) == did(failed=1)
    logger.remove(sink)
    assert "workflow instance 1: its deadline couldn't be handled (ValueError)" in str(lines) and SECRET not in str(lines)
    first, second = tasks(office)
    assert (first.overdue_at, first.timer_at) == (None, office.now + timedelta(seconds=Env.WORKFLOWS_DEADLINE_RETRY_SECONDS))
    assert office.emitted == [] and len(office.told) == 2 and second.timer_at < office.now
    assert tick(office) == did(overdue=1)  # the next one has its turn
    assert [t.overdue_at is not None for t in tasks(office)] == [False, True]
    assert tick(office) == COUNTS
    office.later(seconds=Env.WORKFLOWS_DEADLINE_RETRY_SECONDS)
    assert tick(office) == did(overdue=1) and office.emitted == ["sla.breached"] * 2


def test_one_that_cannot_even_be_put_off_stays_due(office, monkeypatch):
    two(office, approval(deadline=within()))
    office.later(hours=9)
    real = deadlines._handle

    def lost(db, instance_id, organisation_id):
        if instance_id == 1:
            raise ConnectionError(SECRET)
        return real(db, instance_id, organisation_id)

    with monkeypatch.context() as failing:
        failing.setattr(deadlines, "_handle", lost)
        failing.setattr(deadlines, "_postpone", lambda *a: (_ for _ in ()).throw(ConnectionError()))
        assert tick(office) == did(overdue=1, broken=1)
    assert tick(office) == did(overdue=1)


def test_the_time_a_run_may_take_is_limited(office, monkeypatch):
    two(office, approval(deadline=within()))
    office.later(hours=9)
    clock = iter((0, 0, 99))
    with monkeypatch.context() as slow:
        slow.setattr(deadlines.time, "monotonic", lambda: next(clock))
        assert tick(office) == did(overdue=1)
    assert tick(office) == did(overdue=1)  # what was left


def test_the_response_and_then_the_instance_are_held(office, monkeypatch):
    start(office, asks(approval(deadline=within())))
    office.later(hours=8)
    order = []
    monkeypatch.setattr(workflows_repo, "limit_waits", lambda db: order.append("limits"))
    monkeypatch.setattr(subs_repo, "lock_submission", lambda db, id: order.append(("submission", id)))
    lock, read = workflows_repo.lock_waiting_instance, tasks_repo.round_tasks
    monkeypatch.setattr(workflows_repo, "lock_waiting_instance", lambda *a: order.append(("instance", a[1])) or lock(*a))
    monkeypatch.setattr(tasks_repo, "round_tasks", lambda *a: order.append("tasks") or read(*a))
    tick(office)
    assert order == ["limits", ("submission", 500), ("instance", 1), "tasks"]


# --- what never fires ---


def test_what_is_decided_cancelled_or_stopped_never_fires(office):
    [task] = start(office, asks(approval(deadline=within(escalation=HEAD))))
    decide(office, 3, task.id)
    office.later(days=1)
    assert tick(office) == COUNTS  # the engine hasn't gone on yet
    office.run()
    assert tick(office) == COUNTS


def test_a_vote_that_settles_it_ends_the_timers_of_the_others(office):
    first, *_ = start(office, asks(approval(someone(3), someone(4), someone(6), mode="all", deadline=within())))
    decide(office, 3, first.id, R)
    assert [t.status for t in tasks(office)] == ["done", "cancelled", "cancelled"]
    office.later(days=1)
    assert tick(office) == COUNTS


def test_a_workflow_that_stopped_has_no_timers(office):
    start(office, asks(approval(deadline=within())))
    with database.organisation_session(ORG) as db:
        engine.stop(db, workflows_repo.get_instance(db, 1, ORG), "step_error")
        db.commit()
    office.later(days=1)
    assert tick(office) == COUNTS and office.emitted == []


def test_a_round_that_is_over_is_not_found(office):
    start(office, asks(approval(deadline=within())))
    office.change(round=99)
    office.later(days=1)
    assert tick(office) == COUNTS
    assert deadlines.run([(1, ORG)]) == did(skipped=1)


# --- organisations ---


def test_each_instance_is_handled_in_its_own_organisation(office):
    start(office, asks(approval(deadline=within())))
    office.later(hours=8)
    assert deadlines.run([(1, OTHER)]) == did(skipped=1)
    assert tasks(office)[0].overdue_at is None and office.emitted == []
    office.sessions.clear()
    office.worked_as.clear()
    assert tick(office) == did(overdue=1)
    assert office.sessions == [ORG] and set(office.worked_as) == {str(ORG)}


def test_the_system_session_only_finds_what_is_due(monkeypatch):
    used = []

    def due(db):
        used.append((db.info.get(SYSTEM), organisation_of(db)))
        return [(1, ORG)]

    monkeypatch.setattr(returns, "due", due)
    monkeypatch.setattr(returns, "run", lambda instances: used.append(instances) or {"returned": 1})
    monkeypatch.setattr(deadlines, "due", due)
    monkeypatch.setattr(deadlines, "run", lambda instances: used.append(instances) or {"overdue": 1})
    assert registry.run_workflow_deadlines() == {"overdue": 1}
    assert used == [(True, None), [(1, ORG)]] * 2  # what goes back first (E4.2), then the deadlines


def test_the_job_runs_after_the_steps_and_before_the_deliveries():
    names = list(registry.JOBS)
    assert names[names.index("workflows.run") + 1] == "workflows.deadlines"
    assert names.index("workflows.deadlines") < names.index("notifications.deliver")
    assert registry.JOBS["workflows.deadlines"].every_seconds == Env.WORKFLOWS_DEADLINE_SECONDS


class Asked:
    def __init__(self):
        self.sent = []

    def execute(self, stmt):
        compiled = stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        self.sent.append(" ".join(str(compiled).split()))
        return SimpleNamespace(scalar_one_or_none=lambda: None) if "FOR UPDATE" in self.sent[-1] else []


def test_the_queue_and_the_lock_on_postgres():
    db = Asked()
    assert tasks_repo.due_timers(db, now=at(24, 9), limit=7) == []
    workflows_repo.lock_waiting_instance(db, 1, ORG)
    tasks_repo.postpone_timers(db, 1, ORG, now=at(24, 9), until=at(24, 10))
    queue, lock, later = db.sent
    assert queue == (
        "SELECT due.instance_id, due.organisation_id FROM (SELECT workflow_tasks.instance_id AS instance_id, "
        "workflow_tasks.organisation_id AS organisation_id, min(workflow_tasks.timer_at) AS since, row_number() OVER "
        "(PARTITION BY workflow_tasks.organisation_id ORDER BY min(workflow_tasks.timer_at), "
        "workflow_tasks.instance_id) AS turn FROM workflow_tasks JOIN workflow_instances "
        "ON workflow_instances.id = workflow_tasks.instance_id WHERE workflow_tasks.status = 'open' AND "
        "workflow_tasks.timer_at <= '2026-12-24 09:00:00+00:00' AND workflow_tasks.paused_at IS NULL AND "
            "workflow_instances.status = 'waiting' AND "
        "workflow_instances.round = workflow_tasks.round AND NOT (EXISTS (SELECT organisations.id FROM organisations "
        "WHERE organisations.id = workflow_tasks.organisation_id AND organisations.subscription_end < '2026-12-24')) "
        "GROUP BY workflow_tasks.instance_id, workflow_tasks.organisation_id) AS due WHERE due.turn <= 7 "
        "ORDER BY due.turn, due.since, due.instance_id LIMIT 7"
    )
    assert "workflow_instances.organisation_id = 10" in lock and "status = 'waiting'" in lock
    assert lock.endswith("FOR UPDATE SKIP LOCKED")
    assert "workflow_tasks.organisation_id = 10" in later and "workflow_tasks.timer_at <= " in later


# --- messages: who, and what ---


def test_who_is_asked_is_told(office):
    office.people[2].role_id = HR  # and is left out of their own approval
    start(office, asks(approval(someone(3), HOLDS_HR)))
    assert said(office) == [(3, "approval", "/tasks/1"), (6, "approval", "/tasks/2"), (7, "approval", "/tasks/2")]
    assert office.told[0].params == {"step": "W1", "form": office.form.name, "submission_id": 500}


def test_a_step_is_called_by_its_name(office):
    step = {**approval(deadline=within()), "name": "Manager approval"}
    start(office, asks(step))
    [message] = office.told
    # 17:00 in UTC, 19:00 in Cairo
    assert message.params == {"step": "Manager approval", "form": office.form.name, "due": "2026-12-24 19:00",
                              "submission_id": 500}
    assert list(message.params)[-1] == "submission_id"


def test_someone_with_two_tasks_of_a_step_is_told_once(office):
    office.people[3].role_id = HR
    start(office, asks(approval(someone(3), HOLDS_HR)))
    assert said(office) == [(3, "approval", "/tasks/1"), (6, "approval", "/tasks/2"), (7, "approval", "/tasks/2")]


def test_in_turn_each_is_told_when_their_turn_comes(office):
    start(office, asks(approval(someone(3), someone(4), mode="sequential")))
    assert said(office) == [(3, "approval", "/tasks/1")]
    # an admin gives the turn that hasn't come to someone else: nothing to do yet
    assert reassign(office, 2, 6).status_code == 200
    assert len(office.told) == 1
    decide(office, 3, 1)
    office.run()
    assert said(office)[1:] == [(6, "approval", "/tasks/2")]


def test_a_returned_response_goes_to_its_sender_and_the_outcome_too(office):
    start(office, asks(approval(on_reject="return")))
    decide(office, 3, 1, R, comment=WORDS)
    office.run()
    assert said(office)[1:] == [(2, "returned", "/tasks/2")]
    call(office, 2, "POST", "/2/resubmit", {"answers": {"1": "2"}, "decision_key": KEY})
    office.run()
    decide(office, 3, 3)
    office.run()
    assert said(office)[2:] == [(3, "approval", "/tasks/3"), (2, "approved", "/submissions/mine")]
    assert WORDS not in str([m.params for m in office.told])


@pytest.mark.parametrize("outcome, expected", [
    (A, [(2, "approved", "/submissions/mine")]), (R, [(2, "rejected", "/submissions/mine")]), ("completed", []),
])
def test_only_an_answer_to_a_request_is_an_outcome_to_tell(office, outcome, expected):
    office.publish(document(node("e", "end", outcome=outcome), links=[("t", "next", "e")]))
    office.event()
    office.run()
    assert office.instance.status == "completed" and said(office) == expected


def test_an_admin_who_reassigns_tells_the_one_who_has_it_now(channels, office):
    start(office, asks(approval(deadline=within(), channels=["in_app", "email", "slack"])))
    before = len(channels())
    reassign(office, 1, 4)
    assert said(office)[1:] == [(4, "approval_due", "/tasks/1")]
    assert channels()[before:] == [("email", 4, "approval_due", "/tasks/1")]
    reassign(office, 1, 4)  # theirs already
    assert len(office.told) == 2


def test_people_get_their_own_link_and_a_channel_one_post(channels, office):
    every = ["in_app", "email", "sms", "whatsapp", "slack", "teams"]
    start(office, asks(approval(someone(3), someone(4), mode="all", deadline=within(), channels=every)))
    direct = [(c, who, "approval_due", f"/tasks/{task}") for who, task in ((3, 1), (4, 2)) for c in every[1:4]]
    shared = [(c, None, "approval_due", "/tasks") for c in ("slack", "teams")]
    assert channels() == [*direct, *shared]
    assert said(office) == [(3, "approval_due", "/tasks/1"), (4, "approval_due", "/tasks/2")]
    for hours, what in ((6, "reminder"), (2, "overdue")):
        before = len(channels())
        office.later(hours=hours)
        tick(office)
        assert [d for d in channels()[before:] if d[0] in ("slack", "teams")] == [
            ("slack", None, what, "/tasks"), ("teams", None, what, "/tasks")]


def test_the_channel_hears_of_an_escalation_but_not_that_it_is_yours(channels, office):
    start(office, asks(approval(someone(4), deadline=within(remind=None, escalation=HEAD), channels=["email", "slack"])))
    before = len(channels())
    office.later(hours=8)
    tick(office)
    assert channels()[before:] == [("email", 3, "escalated_to_you", "/tasks/1"), ("slack", None, "escalated", "/tasks")]
    decide(office, 3, 1)
    office.run()
    # the end's own channels: in the app and by email
    assert channels()[before + 2:] == [("email", 2, "approved", "/submissions/mine")]


def test_no_channels_and_no_people_send_nothing_and_stop_nothing(channels, office):
    start(office, asks(approval(deadline=within(escalation=HEAD), channels=[])))
    office.later(hours=8)
    assert tick(office) == did(overdue=1)
    assert channels() == [] and office.told == []


def test_with_nobody_left_to_tell_the_deadline_still_passes(office):
    start(office, asks(approval(deadline=within())))
    office.people[3].is_active = False
    office.later(hours=8)
    assert tick(office) == did(overdue=1)
    assert len(office.told) == 1 and entry(office, "deadline_passed")["recipients"] == 0
    assert office.emitted == ["sla.breached"]


def test_with_nobody_left_to_tell_the_channel_still_hears_of_it(channels, office):
    start(office, asks(approval(deadline=within(), channels=["in_app", "slack", "teams"])))
    office.people[3].is_active = False
    before = len(channels())
    office.later(hours=8)
    assert tick(office) == did(overdue=1)
    assert channels()[before:] == [("slack", None, "overdue", "/tasks"), ("teams", None, "overdue", "/tasks")]
    log = entry(office, "deadline_passed")
    assert (log["recipients"], log["in_app"], log["deliveries"]) == (0, 0, 2)


def anonymous(world, sender):
    """The response is `sender`'s, and nobody may know."""
    me = EmployeePrincipal(id=sender, jti="", organisation_id=ORG)
    world.submission.user_id = world.submission.employee = None
    world.submission.respondent_key = submissions_service._anonymous_key(world.form.id, me)


def test_nothing_hints_who_sent_an_anonymous_response(office):
    anonymous(office, 6)
    start(office, asks(approval({**HOLDS_HR, "unit_id": 40}, deadline=within())))
    # leaving 6 out would tell 7 who it was
    assert said(office) == [(6, "approval_due", "/tasks/1"), (7, "approval_due", "/tasks/1")]
    decide(office, 7, 1)
    office.run()
    assert office.instance.outcome == A and len(office.told) == 2


@pytest.mark.parametrize("sender", [3, 6])  # the head of unit 40, and somebody else
def test_a_late_approval_of_an_anonymous_response_says_nothing_of_its_sender(office, sender):
    # all that anyone can see is the same, whoever sent it
    anonymous(office, sender)
    assert late(office, approval(someone(4), deadline=within(escalation=in_unit(40)))) == [(4, "overdue", "/tasks/1")]
    passed = entry(office, "deadline_passed")
    assert (passed["escalation"], passed["reason"]) == ("reassign", "anonymous_response")
    [task] = tasks(office)
    assert task.assignee_id == 4 and "reassigned" not in task.trace


def test_a_late_task_about_an_anonymous_response_still_goes_to_the_head(office):
    # nothing to approve, so the head may have sent it
    anonymous(office, 3)
    step = node("ask", "task", assignees=[someone(4)], deadline=within(escalation=in_unit(40)))
    assert late(office, step) == [(3, "escalated_to_you", "/tasks/1")]


def test_no_message_or_log_entry_has_an_answer_a_comment_or_a_name(channels, office):
    """But why it was rejected, to its sender alone."""
    office.publish(document(
        {**approval(someone(4), deadline=within(escalation=HEAD), channels=["in_app", "email", "slack"]), "name": "HR"},
        node("ok", "end", outcome=A), node("no", "end", outcome=R),
        links=[("t", "next", "ask"), ("ask", "approved", "ok"), ("ask", "rejected", "no")],
    ))
    office.event()
    office.run()
    for hours in (6, 2):
        office.later(hours=hours)
        tick(office)
    decide(office, 3, 1, R, comment=WORDS)
    office.run()
    rows = [*office.told, *office.rows(NotificationDelivery)]
    assert {m.template for m in rows} == {f"workflow.{t}" for t in (
        "approval_due", "reminder", "escalated", "escalated_to_you", "rejected_because")}
    told_why = [r for r in rows if r.template == "workflow.rejected_because"]
    assert [(r.recipient_id, r.params["reason"], r.params["submission_id"]) for r in told_why] == [(2, WORDS, 500)] * 2
    rows = [r for r in rows if r not in told_why]
    for row in rows:
        assert set(row.params) <= {"step", "form", "due", "submission_id"} and row.params["submission_id"] == 500
    kept = str([vars(r) for r in (*rows, *office.rows(AuditEvent), *office.rows(OutboxEvent))])
    assert SECRET not in kept and WORDS not in kept and "P2" not in kept

    # and with the response they go
    with database.SystemSession() as db:
        retention_repo.delete_workflow_messages(db, organisation_id=ORG, submission_ids=[500])
        db.commit()
    assert office.told == [] and channels() == []


# --- templates and the document ---


def test_every_message_reads_well_in_both_languages():
    ours = {name for name in templates.TEMPLATES if name.startswith("workflow.")}
    assert ours == {f"workflow.{t}" for t in (
        "approval", "approval_due", "task", "task_due", "returned", "reminder", "overdue", "escalated",
        "escalated_to_you", "approved", "rejected", "rejected_because", "form", "form_due", "stopped",
    )}
    ours -= {"workflow.stopped"}  # says nothing of the response (test_workflow_failures_e41)
    params = {"step": "STEP", "form": "FORM", "due": "DUE", "submission_id": 5, "reason": "WHY"}
    timed = {"approval_due", "task_due", "form_due", "reminder", "overdue", "escalated", "escalated_to_you"}
    for name in ours:
        assert set(templates.TEMPLATES[name]) == {"en", "ar"}
        for locale in templates.LOCALES:
            text = templates.render(name, params, locale)
            assert "FORM" in text.title + text.body and "5" not in text.title + text.body
            assert ("DUE" in text.body) == (name.removeprefix("workflow.") in timed)
            assert ("WHY" in text.body) == (name == "workflow.rejected_because")


def test_a_bad_escalation_names_its_field():
    doc = asks(approval(deadline=within(escalation={"kind": "notify", "recipients": [{"kind": "role", "role_id": "x"}]})))
    with pytest.raises(ValueError) as refused_:
        WorkflowDocument.model_validate(doc)
    [error] = refused_.value.errors()
    assert workflows_service._field_path(error["loc"]) == [
        "nodes", 1, "config", "deadline", "escalation", "recipients", 0, "role_id"]


# --- answers in a notify node's message ---


def test_answers_in_a_message_read_as_the_respondent_saw_them(world):
    world.form.fields = [
        FormField(id=i, key=key, question=key, type=type, order=i, is_required=False, score_weight=0.0, **more)
        for i, (key, type, more) in enumerate([
            ("size", "single_choice", {"options": ["S", "M"], "config": {"allow_other": True}}),
            ("tags", "multi_choice", {"options": ["a", "b"], "config": {"allow_other": True}}),
            ("grid", "choice_grid", {"config": {"rows": ["Clean", "Fast"], "columns": ["Yes", "No"]}}),
        ], start=1)
    ]
    republish(world.form)
    world.respond(501)
    world.submissions[501].answers = {"1": "Huge", "2": ["a", "mine"], "3": {"Clean": "No", "Fast": "Yes"}}
    world.publish(document(
        tell(params={"title": {"var": "q.size"}, "body": {"var": "q.tags"}, "grid": {"var": "q.grid"},
                     "row": {"var": "q.grid.1"}, "rule": {"==": [{"var": "q.size"}, "__other__"]}}),
        node("done", "end"), links=[("t", "next", "tell"), ("tell", "next", "done")], fields={},
    ))
    world.event(submission=501)
    world.run()
    [message] = world.told
    assert message.params == {
        "title": "Huge", "body": "a, mine", "grid": "Clean: No, Fast: Yes", "row": "Yes", "rule": "true",
        "submission_id": 501,
    }
