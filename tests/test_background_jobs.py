"""Worker pieces that don't need Redis or Celery running: the Redis rate
limiter's fallback, the expiry sweep, the retry/failed-job policy, and the
event relay (on an in-memory SQLite)."""

import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import redis
from celery import Celery
from click.testing import CliRunner
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session, sessionmaker

import scripts
from common import db_scope, rate_limit
from common.rate_limit import RedisSlidingWindowLimiter, SlidingWindowLimiter
from common.worker import base_task
from common.worker.base_task import JobTask
from config import EventsEnv, RedisEnv
from modules.events import repository as events_repo
from modules.events import service as events
from modules.events.model import OutboxEvent, ProcessedEvent
from modules.jobs import service as jobs_service
from modules.jobs.model import FailedJob
from modules.submissions import repository as subs_repo
from modules.submissions import service as subs_service
from modules.submissions.model import Submission


class _FakeRedis:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, []

    def register_script(self, _lua):
        def run(keys, args):
            self.calls.append((keys, args))
            if self.error:
                raise self.error
            return self.result

        return run


def test_redis_limiter_allows_when_script_returns_nil(monkeypatch):
    fake = _FakeRedis(result=None)
    monkeypatch.setattr(rate_limit, "get_redis", lambda: fake)
    limiter = RedisSlidingWindowLimiter(SlidingWindowLimiter())
    assert limiter.hit("public-submit:t:a@b.io", 5, 60) is None
    (keys, args), = fake.calls
    # the key is hashed and prefixed: no email or IP is stored in Redis
    assert keys[0].startswith(RedisEnv.REDIS_KEY_PREFIX + "rl:")
    assert "a@b.io" not in keys[0]
    assert args[1:3] == [60, 5]


def test_redis_limiter_returns_retry_after_when_full(monkeypatch):
    monkeypatch.setattr(rate_limit, "get_redis", lambda: _FakeRedis(result=b"12.5"))
    limiter = RedisSlidingWindowLimiter(SlidingWindowLimiter())
    assert limiter.hit("k", 1, 60) == 12.5


def test_redis_limiter_falls_back_to_memory_when_redis_is_down(monkeypatch):
    fake = _FakeRedis(error=redis.ConnectionError("down"))
    monkeypatch.setattr(rate_limit, "get_redis", lambda: fake)
    limiter = RedisSlidingWindowLimiter(SlidingWindowLimiter())
    assert limiter.hit("k", 1, 60) is None
    assert limiter.hit("k", 1, 60) is not None  # counted in memory


def test_expiry_sweep_uses_the_grace_period(monkeypatch):
    seen = {}

    def fake_expire(db, cutoff):
        seen["cutoff"] = cutoff
        return [(Submission(id=i, form_id=9, status="expired", attempt_number=1), 4) for i in (1, 2, 3)]

    class _Db:
        commits = 0

        def add(self, obj):
            seen.setdefault("added", []).append(obj)

        def commit(self):
            self.commits += 1

    db = _Db()
    monkeypatch.setattr(subs_repo, "expire_open_submissions_before", fake_expire)
    now = subs_service._now()
    monkeypatch.setattr(subs_service, "_now", lambda: now)
    assert subs_service.expire_abandoned_attempts(db) == 3
    assert seen["cutoff"] == now - subs_service.GRACE
    # one submission.expired event per attempt, committed with the update
    assert [(e.event_type, e.aggregate_id, e.organisation_id) for e in seen["added"]] == [
        ("submission.expired", i, 4) for i in (1, 2, 3)
    ]
    assert db.commits == 1


def test_jobs_retry_with_backoff_from_env():
    assert JobTask.autoretry_for == (Exception,)
    assert JobTask.max_retries == RedisEnv.JOB_MAX_RETRIES
    assert JobTask.retry_backoff is True
    assert JobTask.retry_backoff_max == RedisEnv.JOB_RETRY_BACKOFF_MAX_SECONDS


def _demo_task():
    app = Celery("test", set_as_current=False)

    @app.task(base=JobTask, name="demo.task", shared=False)
    def demo():
        return None

    return demo


class _Session:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_final_failure_is_logged_to_failed_jobs(monkeypatch):
    recorded = {}
    monkeypatch.setattr(base_task, "system_session", _Session)
    monkeypatch.setattr(jobs_service, "record_failure", lambda db, **kw: recorded.update(kw))

    task = _demo_task()
    task.push_request(retries=3)
    try:
        task.on_failure(ValueError("boom"), "tid-1", (1,), {"a": 2}, None)
    finally:
        task.pop_request()

    assert recorded["task_id"] == "tid-1"
    assert recorded["task_name"] == "demo.task"
    assert recorded["retries"] == 3
    assert str(recorded["error"]) == "boom"


def test_failure_logging_errors_are_swallowed(monkeypatch):
    def broken(db, **kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(base_task, "system_session", _Session)
    monkeypatch.setattr(jobs_service, "record_failure", broken)
    task = _demo_task()
    task.push_request(retries=0)
    try:
        task.on_failure(ValueError("boom"), "tid-2", (), {}, None)  # must not raise
    finally:
        task.pop_request()


def test_purge_keeps_the_retention_window(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        jobs_service.repository, "delete_failed_jobs_before",
        lambda db, cutoff: seen.setdefault("cutoff", cutoff) and 4,
    )
    assert jobs_service.purge_old_failures(db=None) == 4
    age = subs_service._now() - seen["cutoff"]
    assert abs(age - timedelta(days=RedisEnv.FAILED_JOB_RETENTION_DAYS)) < timedelta(seconds=5)


# --- the event relay ---------------------------------------------------------------------

_TABLES = """
CREATE TABLE event_outbox (
    id INTEGER PRIMARY KEY, event_type TEXT, aggregate_type TEXT, aggregate_id INTEGER, organisation_id INTEGER,
    payload TEXT, status TEXT, attempts INTEGER, last_error TEXT, created_at DATETIME, available_at DATETIME,
    processed_at DATETIME
);
CREATE TABLE processed_events (
    event_id INTEGER REFERENCES event_outbox (id) ON DELETE CASCADE, handler TEXT,
    processed_at DATETIME DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (event_id, handler)
);
CREATE TABLE failed_jobs (
    id INTEGER PRIMARY KEY, task_id TEXT, task_name TEXT, args TEXT, kwargs TEXT, retries INTEGER, error TEXT,
    traceback TEXT, failed_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
"""


class Killed(BaseException):
    """The process dies inside a handler: nothing after it runs, and the
    database rolls back what wasn't committed."""


class _Outbox:
    """The relay's tables, a clock and the handlers, by name. SQLite has no
    row locks: test_the_relay_locks_with_skip_locked reads the SQL for them."""

    def __init__(self, maker):
        self.maker = maker
        self.now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        self.handlers = {}

    def add(self, event_id, **values):
        values = {"status": "pending", "attempts": 0, "available_at": self.now, **values}
        with self.maker() as db:
            db.add(OutboxEvent(id=event_id, event_type="demo", aggregate_type="submission", aggregate_id=5,
                               organisation_id=10, payload={}, created_at=self.now, **values))
            db.commit()

    def relay(self):
        """One run by a process of its own."""
        with self.maker() as db:
            return events.relay(db)

    def later(self, **delta):
        self.now += timedelta(**delta)

    def event(self, event_id):
        with self.maker() as db:
            e = db.get(OutboxEvent, event_id)
            return e and SimpleNamespace(status=e.status, attempts=e.attempts, last_error=e.last_error,
                                         processed_at=e.processed_at,
                                         available_at=e.available_at.replace(tzinfo=timezone.utc))

    def finished(self, event_id):
        with self.maker() as db:
            return events_repo.processed_handlers(db, event_id)

    def failed_jobs(self):
        with self.maker() as db:
            return [(j.task_id, j.task_name, j.retries, j.error)
                    for j in db.execute(select(FailedJob).order_by(FailedJob.id)).scalars()]


@pytest.fixture
def outbox(monkeypatch):
    uri = f"file:{uuid.uuid4().hex}?mode=memory&cache=shared"
    keep = sqlite3.connect(uri, uri=True)  # the database lasts as long as a connection to it
    keep.executescript(_TABLES)
    engine = create_engine(f"sqlite:///{uri}&uri=true")

    @event.listens_for(engine, "connect")
    def connected(raw, record):
        raw.isolation_level = None  # BEGIN is sent below, so savepoints work

    @event.listens_for(engine, "begin")
    def begun(connection):
        connection.exec_driver_sql("BEGIN")

    # as db.SystemSession, without its hook: SQLite has no set_config
    box = _Outbox(sessionmaker(bind=engine, autoflush=False, class_=Session, info={db_scope.SYSTEM: True}))
    monkeypatch.setattr(events, "_now", lambda: box.now)
    monkeypatch.setattr(events, "handlers_for", lambda event_type: dict(box.handlers))
    yield box
    engine.dispose()
    keep.close()


def test_an_event_that_succeeds_is_done_in_one_run(outbox):
    ran = []
    outbox.handlers["demo"] = lambda db, e: ran.append((e.id, db_scope.organisation_of(db)))
    outbox.add(1)
    assert outbox.relay() == {"done": 1, "retrying": 0, "failed": 0, "skipped": 0}
    assert ran == [(1, 10)]
    assert outbox.event(1).status == "done" and outbox.finished(1) == {"demo"}
    outbox.later(days=1)
    assert outbox.relay() == {"done": 0, "retrying": 0, "failed": 0, "skipped": 0}
    assert ran == [(1, 10)]


def test_a_handler_that_kills_the_process_does_not_block_other_events(outbox):
    ran = []

    def demo(db, e):
        ran.append(e.id)
        if e.id == 1:
            raise Killed

    outbox.handlers["demo"] = demo
    outbox.add(1)
    outbox.add(2)
    with pytest.raises(Killed):
        outbox.relay()
    first = outbox.event(1)
    assert (first.status, first.attempts) == ("pending", 1)  # the crash counts
    assert first.available_at == outbox.now + timedelta(minutes=1)
    assert outbox.finished(1) == set()

    # the next run goes on with the others
    assert outbox.relay() == {"done": 1, "retrying": 0, "failed": 0, "skipped": 0}
    assert ran == [1, 2] and outbox.event(2).status == "done"


def test_an_event_that_keeps_killing_the_process_is_given_up_on(outbox):
    ran = []

    def demo(db, e):
        ran.append(e.id)
        raise Killed

    outbox.handlers["demo"] = demo
    outbox.add(1)
    for _ in range(EventsEnv.EVENTS_MAX_ATTEMPTS):
        with pytest.raises(Killed):
            outbox.relay()
        outbox.later(days=1)
    assert outbox.event(1).status == "pending" and outbox.failed_jobs() == []

    assert outbox.relay() == {"done": 0, "retrying": 0, "failed": 1, "skipped": 0}
    assert len(ran) == EventsEnv.EVENTS_MAX_ATTEMPTS  # not run once more
    e = outbox.event(1)
    assert e.status == "failed" and "process stopped" in e.last_error and e.processed_at is not None
    [(task_id, task_name, retries, error)] = outbox.failed_jobs()
    assert (task_id, task_name, retries) == ("event-1", "event:demo:demo", EventsEnv.EVENTS_MAX_ATTEMPTS)
    assert "process stopped" in error


def test_a_failing_handler_is_retried_with_backoff_then_given_up_on(outbox):
    def demo(db, e):
        raise ValueError("no")

    outbox.handlers["demo"] = demo
    outbox.add(1)
    last = EventsEnv.EVENTS_MAX_ATTEMPTS
    for attempt in range(1, last):
        assert outbox.relay() == {"done": 0, "retrying": 1, "failed": 0, "skipped": 0}
        e = outbox.event(1)
        assert (e.status, e.attempts, e.last_error) == ("pending", attempt, "demo: ValueError: no")
        assert e.available_at == outbox.now + timedelta(minutes=2 ** (attempt - 1))
        assert outbox.relay()["retrying"] == 0  # not due yet
        outbox.now = e.available_at
    assert outbox.relay() == {"done": 0, "retrying": 0, "failed": 1, "skipped": 0}
    assert outbox.event(1).status == "failed"
    assert outbox.failed_jobs() == [("event-1", "event:demo:demo", last, "ValueError: no")]


def _between_claim_and_handling(monkeypatch, act):
    """Runs `act` once, after a relay's claim is saved and its lock let go,
    before it locks the event again for the handlers."""
    lock, todo = events_repo.lock_pending_event, [act]

    def locked(db, event_id, **claim):
        if claim.get("attempt") is not None and todo:
            todo.pop()()
        return lock(db, event_id, **claim)

    monkeypatch.setattr(events_repo, "lock_pending_event", locked)


def test_a_relay_that_listed_the_event_earlier_leaves_a_claimed_one(outbox, monkeypatch):
    ran, second = [], []
    outbox.handlers["demo"] = lambda db, e: ran.append(e.id)
    outbox.add(1)
    # both relays listed it before either claimed it
    monkeypatch.setattr(events_repo, "pending_event_ids", lambda db, **kw: [1])
    _between_claim_and_handling(monkeypatch, lambda: second.append(outbox.relay()))
    assert outbox.relay() == {"done": 1, "retrying": 0, "failed": 0, "skipped": 0}
    assert second == [{"done": 0, "retrying": 0, "failed": 0, "skipped": 1}]
    assert ran == [1] and outbox.event(1).attempts == 1


@pytest.mark.parametrize("fails, outcome, status", [(False, "done", "done"), (True, "retrying", "pending")])
def test_a_relay_that_stalled_leaves_the_event_to_the_one_that_took_it(outbox, monkeypatch, fails, outcome, status):
    ran, second = [], []

    def demo(db, e):
        ran.append(e.id)
        if fails:
            raise ValueError("no")

    def stall():
        outbox.later(minutes=5)  # past the backoff: the event is due again
        second.append(outbox.relay())

    outbox.handlers["demo"] = demo
    outbox.add(1)
    _between_claim_and_handling(monkeypatch, stall)
    assert outbox.relay() == {"done": 0, "retrying": 0, "failed": 0, "skipped": 1}
    assert second[0][outcome] == 1
    assert ran == [1]
    assert (outbox.event(1).status, outbox.event(1).attempts) == (status, 2)


def _leaves_a_trace(name):
    """A handler whose own change is a failed_jobs row."""
    def demo(db, e):
        db.add(FailedJob(task_id=f"{name}-{e.id}", task_name=name, args=[], kwargs={}, retries=0, error=name))
        db.flush()

    return demo


def test_a_handler_that_dies_leaves_the_earlier_ones_work_and_marker(outbox):
    ran = []

    def dies(db, e):
        ran.append("dies")
        _leaves_a_trace("dies")(db, e)
        if len(ran) == 1:
            raise Killed

    outbox.handlers = {"first": _leaves_a_trace("first"), "dies": dies, "last": _leaves_a_trace("last")}
    outbox.add(1)
    with pytest.raises(Killed):
        outbox.relay()
    assert outbox.finished(1) == {"first"}
    assert [name for _, name, *_ in outbox.failed_jobs()] == ["first"]
    assert outbox.event(1).status == "pending"

    outbox.later(minutes=1)
    assert outbox.relay()["done"] == 1
    # the first isn't run again, and the others are
    assert [name for _, name, *_ in outbox.failed_jobs()] == ["first", "dies", "last"]
    assert outbox.finished(1) == {"first", "dies", "last"}


def test_a_failing_handler_does_not_stop_the_others(outbox):
    def fails(db, e):
        _leaves_a_trace("fails")(db, e)
        raise ValueError("no")

    outbox.handlers = {"first": _leaves_a_trace("first"), "fails": fails, "last": _leaves_a_trace("last")}
    outbox.add(1)
    assert outbox.relay() == {"done": 0, "retrying": 1, "failed": 0, "skipped": 0}
    assert [name for _, name, *_ in outbox.failed_jobs()] == ["first", "last"]
    assert outbox.finished(1) == {"first", "last"}
    assert outbox.event(1).last_error == "fails: ValueError: no"


def test_losing_the_event_midway_does_not_mark_it_done(outbox, monkeypatch):
    ran, second = [], []

    def stall():
        """After the first handler is saved, before the event is locked again."""
        outbox.handlers["last"] = _broken  # so the other relay leaves it pending
        outbox.later(minutes=5)
        second.append(outbox.relay())

    outbox.handlers = {"first": lambda db, e: ran.append("first"), "last": lambda db, e: ran.append("last")}
    outbox.add(1)
    lock, seen = events_repo.lock_pending_event, []

    def locked(db, event_id, **claim):
        if claim.get("attempt") == 1:
            seen.append(1)
            if len(seen) == 2:
                stall()
        return lock(db, event_id, **claim)

    monkeypatch.setattr(events_repo, "lock_pending_event", locked)
    assert outbox.relay() == {"done": 0, "retrying": 0, "failed": 0, "skipped": 1}
    assert second == [{"done": 0, "retrying": 1, "failed": 0, "skipped": 0}]
    assert ran == ["first"]  # "last" is the other relay's to run, or retry
    e = outbox.event(1)
    assert (e.status, e.attempts, e.processed_at) == ("pending", 2, None)
    assert outbox.finished(1) == {"first"}


def test_the_relay_locks_with_skip_locked():
    sent = []

    def execute(stmt):
        sent.append(" ".join(str(stmt.compile(dialect=postgresql.dialect())).split()))
        return SimpleNamespace(scalar_one_or_none=lambda: None)

    db = SimpleNamespace(execute=execute)
    events_repo.lock_pending_event(db, 1, due_by=events._now())
    events_repo.lock_pending_event(db, 1, attempt=2)
    to_claim, to_handle = sent
    assert all(sql.endswith("FOR UPDATE SKIP LOCKED") and "event_outbox.status = " in sql for sql in sent)
    assert "event_outbox.available_at <= " in to_claim
    assert "event_outbox.attempts = " in to_handle


def _give_up_on(outbox, *event_ids, **handlers):
    """Failed events, with whichever of `handlers` finished kept as done."""
    outbox.handlers.update(handlers)
    for event_id in event_ids:
        outbox.add(event_id, attempts=EventsEnv.EVENTS_MAX_ATTEMPTS - 1)
    assert outbox.relay()["failed"] == len(event_ids)


def _broken(db, e):
    raise ValueError("no")


def test_a_failed_event_is_replayed_without_its_finished_handlers(outbox):
    ran = []
    _give_up_on(outbox, 1, works=lambda db, e: ran.append("works"), breaks=_broken)
    assert outbox.finished(1) == {"works"}
    outbox.handlers["breaks"] = lambda db, e: ran.append("breaks")  # fixed since
    outbox.later(days=2)
    assert outbox.relay()["done"] == 0  # not by itself

    with outbox.maker() as db:
        assert events.replay_failed(db) == 1
    e = outbox.event(1)
    assert (e.status, e.attempts, e.available_at, e.processed_at) == ("pending", 0, outbox.now, None)
    assert outbox.relay() == {"done": 1, "retrying": 0, "failed": 0, "skipped": 0}
    assert ran == ["works", "breaks"]
    assert outbox.event(1).status == "done" and outbox.finished(1) == {"works", "breaks"}


def test_replay_takes_only_failed_events_and_only_those_named(outbox):
    _give_up_on(outbox, 1, 2, demo=_broken)
    outbox.add(3, status="done", attempts=1, processed_at=outbox.now)
    with outbox.maker() as db:
        assert events.replay_failed(db, []) == 0
        assert events.replay_failed(db, [2, 3, 99]) == 1
        assert [e.id for e in events.failed_events(db)] == [1]
        assert events.failed_events(db, [2, 3]) == []
    assert [outbox.event(i).status for i in (1, 2, 3)] == ["failed", "pending", "done"]


def test_the_purge_deletes_done_events_and_keeps_failed_ones(outbox):
    long_ago = outbox.now - timedelta(days=EventsEnv.EVENTS_RETENTION_DAYS + 1)
    outbox.add(1, status="done", processed_at=long_ago)
    outbox.add(2, status="failed", processed_at=long_ago)
    outbox.add(3, status="done", processed_at=outbox.now)
    with outbox.maker() as db:
        assert events.purge_old_events(db) == 1
    assert [outbox.event(i) is not None for i in (1, 2, 3)] == [False, True, True]


def test_the_replay_command_lists_the_events_and_asks_first(outbox, monkeypatch):
    monkeypatch.setattr(scripts, "SystemSession", outbox.maker)
    _give_up_on(outbox, 1, 2, demo=_broken)

    def run(*args, **kw):
        return CliRunner().invoke(scripts.cli, ["events:replay", *args], **kw)

    refused = run(input="n\n")
    assert refused.exit_code == 1 and "ValueError: no" in refused.output and "Replay 2 event(s)?" in refused.output
    # how old each is, and what a yes would run
    assert re.search(r"^1  \d{4}-\d\d-\d\d \d\d:\d\d  ", refused.output, re.MULTILINE)
    assert refused.output.count("runs: demo") == 2
    assert [outbox.event(i).status for i in (1, 2)] == ["failed", "failed"]

    one = run("2", "7", "--yes")
    assert one.exit_code == 0, one.output
    assert "left alone: 7" in one.output and "1 event(s) queued again" in one.output
    assert [outbox.event(i).status for i in (1, 2)] == ["failed", "pending"]

    assert run(input="y\n").exit_code == 0
    assert outbox.event(1).status == "pending"
    assert "Nothing to replay." in run().output
