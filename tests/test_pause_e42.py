"""E4.2: pausing and resuming a step's deadline (workflow_tasks.service.pause
and resume), what the deadline job makes of it, and the working time between
two moments (common/services/business_time.py)."""

from datetime import datetime, time, timedelta, timezone

import pytest

import db as database
from common.services import business_time as bt
from modules.calendars.model import BusinessCalendar
from modules.workflow_tasks import repository as tasks_repo
from modules.workflow_tasks.model import WorkflowTask
from tests.test_business_time_e36 import CAIRO, HOLIDAY, at as local
from tests.test_form_steps_e41 import begin, begun, desk  # noqa: F401  (desk is a fixture)
from tests.test_sender_leaks_e37 import events, history
from tests.test_workflow_deadlines_e36 import HEAD, at, did, tick, times, within
from tests.test_workflow_leaks_e41 import log  # noqa: F401  (a fixture)
from tests.test_workflow_tasks_e35 import (
    A, HOLDS_HR, approval, asks, call, decide, make_anonymous, office, reassign, refused, someone, start,  # noqa: F401
    tasks,
)
from tests.workflow_world import ORG, world  # noqa: F401  (a fixture)

PUBLISH, READ = "workflows:publish", "workflows:read"


def put(world, who, what, task=1, *permissions):  # noqa: F811
    return call(world, who, "POST", f"/{task}/{what}", {}, *permissions)


def done(answer):
    assert answer.status_code == 200, answer.text
    return answer.json()


def shift(world, due, *, paused, resumed, timer=None):  # noqa: F811
    """A task due then, paused and resumed at these times: what is left of it."""
    with database.SystemSession() as db:
        task = db.get(WorkflowTask, 1)
        task.due_at, task.timer_at = due, timer or due
        db.commit()
    world.now = paused
    done(put(world, 3, "pause"))
    world.now = resumed
    done(put(world, 3, "resume"))
    return times(tasks(world)[0])


# --- the arithmetic ---


@pytest.mark.parametrize("calendar, start, end, hours", [
    (CAIRO, "2027-01-03 10:00", "2027-01-03 14:00", 4),
    (CAIRO, "2027-01-03 15:00", "2027-01-04 11:00", 4),  # over the evening
    (CAIRO, "2027-01-07 15:00", "2027-01-10 11:00", 4),  # over the weekend
    (HOLIDAY, "2027-01-06 15:00", "2027-01-10 11:00", 4),  # and the holiday before it
    (CAIRO, "2027-01-03 17:00", "2027-01-04 09:00", 0),
    (CAIRO, "2027-01-08 10:00", "2027-01-09 22:00", 0),
    (CAIRO, "2027-01-03 06:00", "2027-01-03 22:00", 8),
    (CAIRO, "2027-01-03 14:00", "2027-01-03 10:00", 0),  # backwards
    (CAIRO, "2027-01-04 08:00", "2027-01-01 08:00", 0),
])
def test_the_working_time_between_two_moments(calendar, start, end, hours):
    assert bt.working_time_between(calendar, local(start, calendar), local(end, calendar)) == timedelta(hours=hours)


def test_it_is_exact_and_undoes_adding():
    start = local("2027-01-07 16:59:30", CAIRO)
    for seconds in (1, 45, 3600, 100_000):
        end = bt.add_working_time(CAIRO, start, timedelta(seconds=seconds))
        assert bt.working_time_between(CAIRO, start, end) == timedelta(seconds=seconds)
    with pytest.raises(ValueError):
        bt.working_time_between(CAIRO, datetime(2027, 1, 3), start)


# --- a pause of the business clock. 24 December 2026 is a Thursday, and Cairo is two hours ahead ---


@pytest.fixture
def step(office):  # noqa: F811
    start(office, asks(approval(deadline=within(clock="business"))))
    return office


@pytest.mark.parametrize("due, paused, resumed, moved", [
    (at(28, 9), at(27, 8), at(27, 12), at(28, 13)),  # inside a day
    (at(27, 9), at(24, 13), at(27, 9), at(27, 13)),  # two hours on Thursday, two on Sunday
    (at(24, 15), at(24, 9), at(24, 13), at(27, 11)),  # due at closing: four hours into Sunday
    (at(24, 14), at(24, 9), at(24, 13), at(27, 10)),  # past closing and the weekend
])
def test_four_business_hours_move_it_by_exactly_four(step, due, paused, resumed, moved):
    got, _ = shift(step, due, paused=paused, resumed=resumed)
    assert got == moved
    assert bt.working_time_between(CAIRO, due, got) == timedelta(hours=4)


def test_a_holiday_does_not_count(step):
    step.add([BusinessCalendar(
        organisation_id=ORG, timezone="Africa/Cairo", weekend_days=[5, 6], work_start=time(9), work_end=time(17),
        holidays=[{"date": "2026-12-27", "name": "Founders"}],
    )])
    got, _ = shift(step, at(28, 9), paused=at(24, 13), resumed=at(28, 9))  # Thursday, then Monday
    assert got == at(28, 13)


@pytest.mark.parametrize("due", [at(27, 15), at(27, 9)])
def test_a_pause_outside_working_hours_moves_nothing(step, due):
    """Also one that is due exactly at closing stays there."""
    assert shift(step, due, paused=at(24, 15), resumed=at(27, 7)) == (due, due)
    assert shift(step, due, paused=at(25, 9), resumed=at(26, 9)) == (due, due)


def test_to_the_second(step):
    got, _ = shift(step, at(27, 9), paused=at(24, 10), resumed=at(24, 10) + timedelta(seconds=90))
    assert got == at(27, 9) + timedelta(seconds=90)


def test_the_reminder_moves_as_much(step):
    assert shift(step, at(28, 9), timer=at(27, 9), paused=at(27, 7), resumed=at(27, 11)) == (at(28, 13), at(27, 13))


def test_the_calendar_clock_counts_every_hour(office):  # noqa: F811
    start(office, asks(approval(deadline=within(8))))  # due at 17, looked at at 15
    office.now = at(24, 10)
    done(put(office, 3, "pause"))
    office.now = at(25, 22)
    done(put(office, 3, "resume"))
    assert times(tasks(office)[0]) == (at(26, 5), at(26, 3))


# --- the job ---


def test_while_it_stands_still_nothing_is_sent(office):  # noqa: F811
    start(office, asks(approval(deadline=within(8, escalation=HEAD))))
    office.now = at(24, 14)
    assert done(put(office, 3, "pause"))["paused"] is True
    office.now = at(30, 9)
    assert tick(office) == did()
    with database.system_session() as db:
        assert tasks_repo.due_timers_depth(db, now=office.now)[0] == 0
    done(put(office, 3, "resume"))
    assert tick(office) == did()  # an hour was left until the reminder
    office.later(hours=1)
    assert tick(office) == did(reminded=1)
    office.later(hours=2)
    assert tick(office) == did(overdue=1)


def test_the_job_looks_again_once_it_holds_the_instance(office):  # noqa: F811
    """Paused after the queue was read."""
    from modules.workflows import deadlines
    start(office, asks(approval(deadline=within(8))))
    office.now = at(24, 14)
    done(put(office, 3, "pause"))
    office.now = at(30, 9)
    assert deadlines.run([(1, ORG)]) == did(skipped=1)


# --- what it does and to whom ---


def test_the_clock_is_the_step_s(office):  # noqa: F811
    start(office, asks(approval(someone(3), someone(4), someone(6), mode="all", deadline=within(8))))
    decide(office, 6, 3)
    done(put(office, 3, "pause"))
    assert [t.paused_at is not None for t in tasks(office)] == [True, True, False]
    other = done(call(office, 4, "GET", "/2"))
    assert (other["paused"], other["can_pause"], other["can_resume"]) == (True, False, True)
    office.later(hours=5)
    resumed = done(put(office, 4, "resume", 2))
    assert (resumed["paused"], resumed["can_pause"], resumed["can_resume"]) == (False, True, False)
    first, second, third = tasks(office)
    assert times(first) == times(second) == (at(24, 22), at(24, 20)) and first.paused_at is None
    assert third.due_at == at(24, 17)
    assert [(e.actor_id, e.data["task_id"], e.data["node"]) for e in office.log("workflow.deadline_paused")] == [(3, 1, "ask")]
    [entry] = office.log("workflow.deadline_resumed")
    assert (entry.actor_id, entry.data["due_at"]) == (4, at(24, 22).isoformat())


def test_again_changes_nothing(office):  # noqa: F811
    start(office, asks(approval(deadline=within(8))))
    done(put(office, 3, "resume"))  # not paused
    done(put(office, 3, "pause"))
    since = tasks(office)[0].paused_at
    office.later(hours=1)
    done(put(office, 3, "pause"))
    assert tasks(office)[0].paused_at == since
    assert len(office.log("workflow.deadline_paused")) == 1 and office.log("workflow.deadline_resumed") == []


def test_when_it_cannot_be(office):  # noqa: F811
    start(office, asks(approval(deadline=within(8))))
    office.now = at(24, 17)
    assert done(call(office, 3, "GET", "/1"))["can_pause"] is False
    refused(put(office, 3, "pause"), 409, "deadline_passed")
    decide(office, 3, 1)
    for what in ("pause", "resume"):
        refused(put(office, 3, what), 409, "closed")


def test_without_a_deadline(office):  # noqa: F811
    start(office, asks(approval()))
    assert done(call(office, 3, "GET", "/1"))["can_pause"] is False
    refused(put(office, 3, "pause"), 409, "no_deadline")


def test_who_may(office):  # noqa: F811
    start(office, asks(approval(HOLDS_HR, deadline=within(8))))
    shown = done(call(office, 6, "GET", "/1"))
    assert shown["can_claim"] and not shown["can_pause"]
    for who, *permissions in ((6,), (4, READ), (4, PUBLISH), (2,), (3, "workflows:update")):  # not taken, not theirs
        for what in ("pause", "resume"):
            refused(put(office, who, what, 1, *permissions), 404, "not_found")
    done(call(office, 6, "POST", "/1/claim"))
    done(put(office, 6, "pause"))
    refused(put(office, 7, "resume"), 404, "not_found")  # it isn't for the role any more
    answer = done(put(office, 4, "resume", 1, PUBLISH, READ))
    assert answer["request"] is None and answer["can_pause"]  # which doesn't open the response


def test_nobody_stops_the_clock_of_their_own_request(office):  # noqa: F811
    start(office, asks(approval(deadline=within(8))))
    refused(put(office, 2, "pause", 1, PUBLISH, READ), 403, "own_request")


def test_who_it_is_about_is_told_nothing(office):  # noqa: F811
    start(office, asks(approval(deadline=within(8))))
    office.submission.subject_employee_id = 3  # since they were asked
    for what in ("pause", "resume"):
        refused(put(office, 3, what), 404, "not_found")
        refused(put(office, 3, what, 1, PUBLISH, READ), 404, "not_found")


def test_it_stays_with_the_step_when_the_task_moves(office):  # noqa: F811
    start(office, asks(approval(deadline=within(8))))
    done(put(office, 3, "pause"))
    assert reassign(office, 1, 4).json()["paused"] is True
    refused(put(office, 3, "resume"), 404, "not_found")
    done(put(office, 4, "resume"))


def test_who_gets_a_paused_task_is_told_no_date(office):  # noqa: F811
    """It will move."""
    start(office, asks(approval(deadline=within(8))))
    done(put(office, 3, "pause"))
    reassign(office, 1, 4)
    assert (office.told[-1].recipient_id, office.told[-1].template) == (4, "workflow.approval")
    assert "due" not in office.told[-1].params
    done(put(office, 4, "resume"))
    reassign(office, 1, 7)
    assert office.told[-1].template == "workflow.approval_due" and office.told[-1].params["due"]


def test_deciding_ends_it(office):  # noqa: F811
    start(office, asks(approval(deadline=within(8))))
    done(put(office, 3, "pause"))
    assert decide(office, 3, 1).json()["paused"] is False
    [past] = done(call(office, 3, "GET", "/1/history"))
    assert past["paused"] is False
    office.later(minutes=1)
    office.run()
    assert office.instance.outcome == A


def test_lists_and_histories_say_it_without_the_time(office):  # noqa: F811
    start(office, asks(approval(deadline=within(8))))
    done(put(office, 3, "pause"))
    [listed] = done(call(office, 3, "GET"))["items"]
    [past] = done(call(office, 3, "GET", "/1/history"))
    for shown in (listed, past, done(call(office, 3, "GET", "/1"))):
        assert shown["paused"] is True and "paused_at" not in shown


def test_a_calendar_that_never_gets_there_changes_nothing(step):
    done(put(step, 3, "pause"))
    step.later(hours=2)
    step.monkeypatch.setattr(bt, "MAX_WALK_DAYS", 0)
    before = tasks(step)[0]
    refused(put(step, 3, "resume"), 409, "deadline_unreachable")
    assert (times(tasks(step)[0]), tasks(step)[0].paused_at) == (times(before), before.paused_at)


# --- the log ---


def test_the_log_hides_who_paused_what_would_say_who_sent_it(log):  # noqa: F811
    """The sender's manager did, and the form is made anonymous later."""
    start(log, asks(approval(deadline=within(8))))
    done(put(log, 3, "pause"))
    done(put(log, 3, "resume"))

    def told(items):
        return [(e["actor_id"], (e["data"] or {}).get("due_at") is not None) for e in items
                if e["action"] in ("workflow.deadline_paused", "workflow.deadline_resumed")]

    assert sorted(told(events(log))) == sorted(told(history(log))) == [(3, False), (3, True)]
    make_anonymous(log)
    assert told(events(log)) == told(history(log)) == [(None, False)] * 2


def test_nor_who_paused_a_form_that_is_anonymous_now(log):  # noqa: F811
    task = begin(log, deadline=within(8))
    done(put(log, 3, "pause", task.id))

    def told(items):
        return [(e["actor_id"], e["ip"]) for e in items if e["action"] == "workflow.deadline_paused"]

    assert [who for who, _ in told(events(log))] == [3]
    log.other.settings = {"anonymous": True}
    assert told(events(log)) == told(history(log)) == [(None, None)]
