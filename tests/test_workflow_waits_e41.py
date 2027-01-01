"""E4.1: the wait node (modules/workflows/waits.py): on at a time, a date or an
event, by whichever way out."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import db as database
from common.events.registry import handlers_for
from modules.events.model import OutboxEvent
from modules.workflows import engine, handlers, waits
from tests.workflow_world import (
    ORG, OTHER, SECRET, Killed, document, node, straight, world,  # noqa: F401  (a fixture)
)

REVIEWED, GRADED = "submission.reviewed", "submission.graded"
DAY = {"amount": 1, "unit": "days"}


def waits_for(world, **config):  # noqa: F811
    """A run that has come to this wait node."""
    ports = [("w", "next", "yes")]
    if config.get("event") and (config.get("duration") or config.get("until")):
        ports.append(("w", "timeout", "late"))
    world.publish(document(
        node("w", "wait", **config), node("yes", "end"), node("late", "end", outcome="rejected"),
        links=[("t", "next", "w"), *ports],
    ))
    world.event()
    world.run()
    return world.instance


def say(world, event_type="submission.status_changed", *, submission=500, organisation_id=ORG):  # noqa: F811
    handlers_for(event_type)["workflows.wake"](None, OutboxEvent(
        id=9, event_type=event_type, aggregate_type="submission", aggregate_id=submission,
        organisation_id=organisation_id, payload={},
    ))


def ended(world):  # noqa: F811
    one = world.instance
    return one.status, one.current_node_id, one.wake_at


# --- a time ---


def test_it_goes_on_once_the_time_has_come(world):  # noqa: F811
    one = waits_for(world, duration=DAY)
    assert (one.status, one.wake_at) == ("waiting", world.now + timedelta(days=1))
    assert world.run()["steps"] == 0
    world.later(hours=23, minutes=59)
    assert world.run()["steps"] == 0 and world.instance.status == "waiting"
    world.later(minutes=1)
    assert world.run() == {**world.run(), "steps": 2, "completed": 1}
    assert ended(world) == ("completed", "yes", None)
    # the answers can be the date, so the log doesn't have it
    assert "wake_at" not in str([e.data for e in world.log()])


def test_a_worker_killed_as_it_goes_on_loses_nothing(world, monkeypatch):  # noqa: F811
    one = waits_for(world, duration=DAY)
    world.later(days=1)

    def dies(step):
        raise Killed

    with monkeypatch.context() as broken:
        broken.setitem(engine.EXECUTORS, "wait", dies)
        with pytest.raises(Killed):
            world.run()
    now = world.instance
    # taken, and still for the same time
    assert (now.status, now.wake_at, now.attempts) == ("running", one.wake_at, 1)
    assert world.run()["steps"] == 0  # its lease isn't over
    world.later(minutes=10)
    world.run()
    assert ended(world) == ("completed", "yes", None)


def test_a_node_come_to_again_waits_again(world):  # noqa: F811
    world.publish(document(
        node("w", "wait", duration=DAY), node("c", "condition", branches=[{"id": "again", "when": True}]),
        node("done", "end"),
        links=[("t", "next", "w"), ("w", "next", "c"), ("c", "again", "w", 1), ("c", "default", "done")],
    ))
    world.event()
    world.run()
    world.later(days=1)
    world.run()
    one = world.instance
    assert (one.status, one.current_node_id, one.wake_at) == ("waiting", "w", world.now + timedelta(days=1))


@pytest.mark.parametrize("value, moment", [
    ("2026-12-26", datetime(2026, 12, 25, 22, tzinfo=timezone.utc)),  # midnight in Cairo
    ("2026-12-26T10:30", datetime(2026, 12, 26, 8, 30, tzinfo=timezone.utc)),
    ("2026-12-26T10:30:00Z", datetime(2026, 12, 26, 10, 30, tzinfo=timezone.utc)),
    ("2026-12-26T10:30:00+04:00", datetime(2026, 12, 26, 6, 30, tzinfo=timezone.utc)),
])
def test_until_a_date_an_answer_gives(world, value, moment):  # noqa: F811
    world.submission.answers["2"] = value
    assert waits_for(world, until={"var": "q.why"}).wake_at == moment


def test_a_date_that_has_passed_goes_on_at_once(world):  # noqa: F811
    world.submission.answers["2"] = "2026-12-01"
    waits_for(world, until={"var": "q.why"})
    assert ended(world) == ("completed", "yes", None)


@pytest.mark.parametrize("value", [None, SECRET, "2026-13-45", "", "0001-01-01", "tomorrow!!"])
def test_what_is_no_date_stops_it(world, value):  # noqa: F811
    world.submission.answers["2"] = value
    one = waits_for(world, until={"var": "q.why"})
    assert (one.status, one.error, one.error_node_id, one.wake_at) == ("failed", "wait_date_invalid", "w", None)


def test_a_number_is_no_date(world):  # noqa: F811
    assert waits_for(world, until={"var": "q.days"}).error == "wait_date_invalid"


# --- an event ---


def test_what_has_happened():
    scored = {"scored": True}
    for scores, graded in ((None, False), ({}, False), (scored, True), ({**scored, "pending": 1}, False),
                           ({**scored, "pending": 1, "overridden": True}, True)):
        assert waits.has_happened(GRADED, SimpleNamespace(scores=scores)) is graded
    for status, reviewed in ((None, False), ("in_review", False), ("approved", True), ("rejected", True)):
        assert waits.has_happened(REVIEWED, SimpleNamespace(review_status=status)) is reviewed


def test_an_event_wakes_it(world):  # noqa: F811
    one = waits_for(world, event=REVIEWED)
    assert (one.status, one.wake_at) == ("waiting", None)
    world.submission.review_status = "in_review"
    say(world)
    assert world.instance.status == "waiting"  # not what it waits for
    world.submission.review_status = "rejected"
    say(world, organisation_id=OTHER)
    say(world, submission=501)
    assert world.instance.status == "waiting"
    say(world)
    assert world.instance.status == "running"
    world.run()
    assert ended(world) == ("completed", "yes", None)
    steps = len(world.log())
    say(world)  # the relay may run it again
    world.run()
    assert len(world.log()) == steps


def test_an_edit_that_makes_the_score_final_wakes_it(world):  # noqa: F811
    waits_for(world, event=GRADED)
    world.submission.scores = {"scored": True}
    say(world, "submission.edited")  # and nothing else is said of it
    world.run()
    assert ended(world) == ("completed", "yes", None)


def test_an_event_that_came_before_is_not_missed(world):  # noqa: F811
    world.submission.scores = {"scored": True}
    waits_for(world, event=GRADED)
    assert ended(world) == ("completed", "yes", None)


@pytest.mark.parametrize("time", [{"duration": DAY}, {"until": "2026-12-25T09:00:00Z"}])
def test_whichever_comes_first(world, time):  # noqa: F811
    waits_for(world, event=REVIEWED, **time)
    world.later(days=1)
    world.run()
    assert ended(world) == ("completed", "late", None)


def test_the_event_before_the_time(world):  # noqa: F811
    assert waits_for(world, event=REVIEWED, duration=DAY).wake_at is not None
    world.submission.review_status = "approved"
    say(world)
    world.run()
    assert ended(world) == ("completed", "yes", None)


def test_one_that_waits_for_people_or_a_time_is_not_woken(world):  # noqa: F811
    waits_for(world, duration=DAY)
    world.submission.review_status = "approved"
    say(world)
    assert world.instance.status == "waiting"


def test_an_error_of_the_handler_never_has_its_text(world, monkeypatch):  # noqa: F811
    def fails(*args):
        raise ValueError(SECRET)

    monkeypatch.setattr(handlers.repository, "lock_waiting_of_response", fails)
    with pytest.raises(RuntimeError) as raised:
        say(world)
    assert "ValueError" in str(raised.value) and SECRET not in str(raised.value)
