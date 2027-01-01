"""T3.7.6: worker health. When the deadline job last finished, how much waits
in each queue, and the alert when the job stops. Only numbers and times ever
leave: no organisation, no content, no error text."""

import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import redis
from celery import Celery
from loguru import logger
from sqlalchemy.dialects import postgresql

import db as database
from common.services import messaging
from common.worker import heartbeat, inline
from common.worker.base_task import JobTask
from common.worker.registry import JOBS, Job
from config import RedisEnv
from config import WorkflowsEnv as Env
from modules.employees import repository as employees_repo
from modules.events import repository as events_repo
from modules.jobs import health, repository
from modules.jobs import service as jobs_service
from modules.notifications import repository as notifications_repo
from modules.workflow_tasks import repository as tasks_repo
from modules.workflows import deadlines, engine
from modules.workflows import repository as workflows_repo
from tests.conftest import employee_token
from tests.test_workflow_tasks_e35 import approval, asks, office, start, world  # noqa: F401  (fixtures)

SECRET = "test-cron-secret"
CRON = {"Authorization": f"Bearer {SECRET}"}
PLATFORM = employee_token(id=6, organisation_id=10, is_platform_admin=True)
START = datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)
RUNS = f"{RedisEnv.REDIS_KEY_PREFIX}jobs:runs"
DONE, SINCE, ALERTED = (f"{RedisEnv.REDIS_KEY_PREFIX}jobs:{k}:workflows.deadlines" for k in ("done", "since", "alerted"))


class FakeRedis:
    """What these keys need of Redis, on the test's clock. `down`: every call fails."""

    def __init__(self, clock):
        self.clock, self.data, self.ends, self.down = clock, {}, {}, False
        self.runs = {}  # the hash of every job's last run (M3 check)

    def _live(self, key):
        if self.down:
            raise redis.ConnectionError("Error 111 connecting to redis-secret-host:6379")
        if key in self.ends and self.ends[key] <= self.clock.now:
            self.data.pop(key, None), self.ends.pop(key)
        return key in self.data

    def get(self, key):
        return self.data[key] if self._live(key) else None

    def set(self, key, value, nx=False, ex=None):
        if self._live(key) and nx:
            return None
        self.data[key] = value.encode()
        self.ends.pop(key, None)
        if ex is not None:
            self.expire(key, ex)
        return True

    def hset(self, key, field, value):
        self._live(key)
        assert key == RUNS
        self.runs[field.encode()] = value.encode()

    def hsetnx(self, key, field, value):
        self._live(key)
        self.runs.setdefault(field.encode(), value.encode())

    def hget(self, key, field):
        self._live(key)
        return self.runs.get(field.encode())

    def hgetall(self, key):
        self._live(key)
        return dict(self.runs)

    def expire(self, key, seconds):
        if self._live(key):
            self.ends[key] = self.clock.now + timedelta(seconds=seconds)

    def delete(self, key):
        self._live(key)
        self.data.pop(key, None)


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=START)
    clock.later = lambda **delta: setattr(clock, "now", clock.now + timedelta(**delta))
    monkeypatch.setattr(heartbeat, "_now", lambda: clock.now)
    monkeypatch.setattr(health, "_now", lambda: clock.now)
    return clock


@pytest.fixture
def store(monkeypatch, clock):
    fake = FakeRedis(clock)
    monkeypatch.setattr(heartbeat, "get_redis", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def _runner(monkeypatch):
    monkeypatch.setattr(RedisEnv, "JOBS_RUNNER", "celery")
    monkeypatch.setattr(RedisEnv, "JOBS_CRON_SECRET", SECRET)
    monkeypatch.setattr(Env, "WORKFLOWS_DEADLINE_ALERT_SECONDS", 300)
    monkeypatch.setattr(Env, "WORKFLOWS_DEADLINE_SECONDS", 60)


@pytest.fixture
def queues(monkeypatch, clock):
    """What each repository answers: (how many, since when)."""
    waiting = {"events": (3, clock.now - timedelta(seconds=90)), "steps": (0, None), "deadlines": (2, clock.now),
               "deliveries": (1, clock.now - timedelta(hours=1))}
    asked = []

    def answer(name):
        return lambda db, *, now: asked.append((db, now)) or waiting[name]

    monkeypatch.setattr(events_repo, "pending_depth", answer("events"))
    monkeypatch.setattr(workflows_repo, "due_depth", answer("steps"))
    monkeypatch.setattr(tasks_repo, "due_timers_depth", answer("deadlines"))
    monkeypatch.setattr(notifications_repo, "due_depth", answer("deliveries"))
    monkeypatch.setattr(repository, "count_failed_since", lambda db, cutoff: 4 if clock.now - cutoff == timedelta(days=1) else 0)
    return asked


@pytest.fixture
def mail(monkeypatch):
    """The emails sent, to two platform admins of two organisations."""
    sent = SimpleNamespace(messages=[], broken=False)

    def send(message):
        if sent.broken:
            raise messaging.MessagingError("smtp: ada@platform.test refused")
        sent.messages.append(message)

    monkeypatch.setattr(messaging, "is_enabled", lambda channel: channel == "email")
    monkeypatch.setattr(messaging, "send", send)
    monkeypatch.setattr(employees_repo, "active_platform_admins",
                        lambda db: [("ada@platform.test", None), ("omar@platform.test", "ar")])
    return sent


@pytest.fixture
def log():
    lines = []
    sink = logger.add(lambda m: lines.append((m.record["level"].name, str(m))), level="INFO")
    yield lines
    logger.remove(sink)


def errors(log):
    return [text for level, text in log if level == "ERROR"]


def tick(clock, times=1):
    for _ in range(times):
        assert jobs_service.run_scheduled_jobs() == {"runner": "celery"}
        clock.later(minutes=1)


# --- writing down that it ran ------------------------------------------------------------


def test_the_inline_runner_writes_down_a_run_that_went_well(store, clock, monkeypatch):
    monkeypatch.setattr(inline.time, "sleep", lambda s: None)
    monkeypatch.setattr(inline, "_record_failure", lambda *a: None)

    def broken():
        raise ValueError

    assert not inline.run(Job(heartbeat.DEADLINES, broken)).ok and store.data == {}
    assert list(store.runs) == [b"failed:workflows.deadlines"]
    assert inline.run(Job("events.relay", lambda: 1)).ok and store.data == {}  # Redis is kept small
    assert inline.run(Job(heartbeat.DEADLINES, lambda: 1)).result == 1
    assert list(store.data) == [DONE] and heartbeat.pulse(heartbeat.DEADLINES).last == clock.now
    assert set(heartbeat.runs().done) == {"events.relay", heartbeat.DEADLINES}


def test_so_does_the_worker(store, clock):
    app = Celery("test", set_as_current=False)

    @app.task(base=JobTask, name=heartbeat.DEADLINES, shared=False)
    def job():
        return 1

    @app.task(base=JobTask, name="events.relay", shared=False)
    def other():
        return 1

    other.apply()
    assert store.data == {}
    assert job.apply().result == 1 and heartbeat.pulse(heartbeat.DEADLINES).last == clock.now
    assert set(heartbeat.runs().done) == {"events.relay", heartbeat.DEADLINES}


def test_the_job_that_is_watched_exists():
    assert heartbeat.WATCHED <= set(JOBS)


@pytest.mark.parametrize("client", ["down", "none", "misconfigured"])
def test_a_job_never_fails_over_it(store, monkeypatch, log, client):
    store.down = True
    if client == "none":
        monkeypatch.setattr(heartbeat, "get_redis", lambda: None)
    if client == "misconfigured":
        monkeypatch.setattr(heartbeat, "get_redis", lambda: (_ for _ in ()).throw(ValueError("redis://secret-host")))
    run = inline.run(Job(heartbeat.DEADLINES, lambda: 1))
    assert (run.ok, run.attempts, run.result) == (True, 1, 1)
    assert "secret" not in str(log)


# --- whether it is on time ----------------------------------------------------------------


def pulse(client):
    res = client.get("/internal/jobs/health", headers=CRON)
    assert set(res.json()) == {"ok", "deadlines_last_run_at"}
    assert res.status_code == (200 if res.json()["ok"] else 503)
    last = res.json()["deadlines_last_run_at"]
    return res.json()["ok"], datetime.fromisoformat(last) if last else None


def the_rest_runs(*but):
    """What else the monitor asks about, just now."""
    heartbeat.scheduler_came()
    for job in {"events.relay", "notifications.deliver", heartbeat.DEADLINES} - {heartbeat.DEADLINES, *but}:
        heartbeat.finished(job)


@pytest.mark.parametrize("stopped", ["scheduler", "events.relay", "notifications.deliver"])
def test_the_monitor_also_hears_of_the_others(client, store, clock, queues, stopped):
    """The deadline job runs all along."""
    the_rest_runs()
    heartbeat.finished(heartbeat.DEADLINES)
    assert pulse(client)[0] is True
    clock.later(seconds=301)
    heartbeat.finished(heartbeat.DEADLINES)
    kept = dict(store.runs)
    the_rest_runs(stopped)
    if stopped == "scheduler":
        store.runs[b"scheduler"] = kept[b"scheduler"]
    assert pulse(client)[0] is False
    # the page inside the app says about the deadline job what it always did
    assert client.get("/jobs/health", headers=PLATFORM).json()["ok"] is True
    the_rest_runs()
    assert pulse(client)[0] is True


def test_one_that_keeps_failing_is_as_late_as_one_that_stopped(client, store, clock):
    the_rest_runs()
    heartbeat.finished(heartbeat.DEADLINES)
    for _ in range(6):
        clock.later(minutes=1)
        the_rest_runs("events.relay")
        heartbeat.finished(heartbeat.DEADLINES)
        heartbeat.failed("events.relay")
    assert pulse(client)[0] is False


def test_a_job_switched_off_is_not_missed(client, store, clock, monkeypatch):
    from config import EventsEnv

    the_rest_runs()
    clock.later(days=1)
    heartbeat.finished(heartbeat.DEADLINES)
    the_rest_runs("events.relay")
    assert pulse(client)[0] is False
    monkeypatch.setattr(EventsEnv, "EVENTS_RELAY_SECONDS", 0)
    assert pulse(client)[0] is True


@pytest.mark.parametrize("production", [True, False])
def test_no_redis_at_all_is_a_problem_in_production(client, monkeypatch, production):
    from config import AuthEnv

    monkeypatch.setattr(AuthEnv, "IS_PRODUCTION", production)
    assert pulse(client) == (not production, None)


def test_on_time_then_late_then_on_time(client, store, clock):
    heartbeat.finished(heartbeat.DEADLINES)
    clock.later(seconds=300)
    assert pulse(client) == (True, START)
    clock.later(seconds=1)
    assert pulse(client) == (False, START)
    heartbeat.finished(heartbeat.DEADLINES)
    assert pulse(client) == (True, clock.now)


def test_never_run_is_late_only_after_the_same_time(client, store, clock):
    assert pulse(client) == (True, None)
    clock.later(seconds=300)
    assert pulse(client) == (True, None)
    clock.later(seconds=1)
    assert pulse(client) == (False, None)


@pytest.mark.parametrize("runner, down, ok", [
    ("celery", True, False),  # the worker gets no jobs either
    ("inline", True, True), ("celery", False, True), ("inline", False, True),
])
def test_without_redis_it_is_unknown(client, store, clock, queues, monkeypatch, log, runner, down, ok):
    """`down`: it is set up and doesn't answer; otherwise there is none."""
    monkeypatch.setattr(RedisEnv, "JOBS_RUNNER", runner)
    heartbeat.finished(heartbeat.DEADLINES)
    clock.later(days=1)
    store.down = down
    if not down:
        monkeypatch.setattr(heartbeat, "get_redis", lambda: None)
    # a monitor isn't told that all is well when nobody can know
    assert pulse(client) == (not down, None)
    body = client.get("/jobs/health", headers=PLATFORM).json()
    assert (body["ok"], body["deadlines_last_run_at"], body["runner"]) == (ok, None, runner)
    assert "secret" not in str(log)


def test_a_longer_interval_is_late_after_three_of_them(client, store, clock, queues, monkeypatch):
    monkeypatch.setattr(Env, "WORKFLOWS_DEADLINE_SECONDS", 600)
    heartbeat.finished(heartbeat.DEADLINES)
    clock.later(seconds=1800)
    assert pulse(client) == (True, START)
    clock.later(seconds=1)
    assert pulse(client) == (False, START)
    assert client.get("/jobs/health", headers=PLATFORM).json()["deadlines_alert_after_seconds"] == 1800


@pytest.mark.parametrize("interval", [0, -1])
@pytest.mark.parametrize("down", [True, False])
def test_a_job_that_is_switched_off_is_never_late(client, store, clock, mail, monkeypatch, log, interval, down):
    monkeypatch.setattr(Env, "WORKFLOWS_DEADLINE_SECONDS", interval)
    heartbeat.finished(heartbeat.DEADLINES)
    clock.later(days=30)
    store.down = down
    assert pulse(client)[0] is not down  # the other jobs are unknown then
    tick(clock, 3)
    assert mail.messages == [] and errors(log) == []


def test_a_last_run_that_redis_dropped_counts_from_then(client, store, clock):
    assert pulse(client) == (True, None) and SINCE in store.data  # the first deploy
    heartbeat.finished(heartbeat.DEADLINES)
    assert SINCE not in store.data
    clock.later(days=90)
    store.data.pop(DONE)
    the_rest_runs()
    assert pulse(client) == (True, None)
    clock.later(seconds=301)
    the_rest_runs()
    assert pulse(client) == (False, None)


def test_the_monitor_s_endpoint_is_guarded_as_the_tick(client, store, monkeypatch):
    monkeypatch.setattr(health, "pulse", lambda: pytest.fail("read without the secret"))
    monkeypatch.setattr(health, "watch", lambda: pytest.fail("ticked without the secret"))

    def same(expected, **kwargs):
        ours, theirs = (client.get(f"/internal/jobs/{p}", **kwargs) for p in ("health", "tick"))
        assert ours.status_code == theirs.status_code == expected
        assert ours.json() == theirs.json()

    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": SECRET}, PLATFORM):
        same(401, headers=headers)
    monkeypatch.setattr(RedisEnv, "JOBS_CRON_SECRET", "")
    for headers in ({}, CRON, {"Authorization": "Bearer "}, PLATFORM):
        same(404, headers=headers)


def test_the_monitor_s_endpoint_opens_no_system_session(client, store, monkeypatch):
    monkeypatch.setattr(database, "SystemSession", lambda: pytest.fail("a system session"))
    assert pulse(client) == (True, None)


# --- the numbers ----------------------------------------------------------------------------


def test_a_platform_admin_reads_how_much_waits(client, store, clock, queues, monkeypatch):
    heartbeat.finished(heartbeat.DEADLINES)
    res = client.get("/jobs/health", headers=PLATFORM)
    assert res.status_code == 200, res.text
    body = res.json()
    assert datetime.fromisoformat(body.pop("checked_at")) == clock.now
    assert datetime.fromisoformat(body.pop("deadlines_last_run_at")) == clock.now
    # exactly these: numbers, times and the names of the queues
    assert body == {
        "ok": True, "runner": "celery", "deadlines_alert_after_seconds": 300, "failed_jobs_24h": 4,
        "queues": [
            {"name": "events", "depth": 3, "lag_seconds": 90},
            {"name": "workflow_steps", "depth": 0, "lag_seconds": None},
            {"name": "deadlines", "depth": 2, "lag_seconds": 0},
            {"name": "deliveries", "depth": 1, "lag_seconds": 3600},
        ],
    }
    assert {now for _, now in queues} == {clock.now}
    monkeypatch.setattr(RedisEnv, "JOBS_RUNNER", "inline")
    clock.later(minutes=6)
    late = client.get("/jobs/health", headers=PLATFORM).json()
    assert (late["ok"], late["runner"]) == (False, "inline")


def test_nobody_else_reads_it(client, store, queues):
    for headers in (employee_token(is_admin=True, permissions=["workflows:read"]), employee_token(id=9, organisation_id=20)):
        res = client.get("/jobs/health", headers=headers)
        assert (res.status_code, res.json()["error"]) == (403, "auth.platform_admin_required")
    assert client.get("/jobs/health").status_code == client.get("/jobs/health", headers=CRON).status_code == 401
    assert queues == []


# --- the queries ----------------------------------------------------------------------------


class Asked:
    def __init__(self):
        self.sql = []

    def execute(self, stmt):
        text = str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
        self.sql.append(" ".join(text.split()))
        return self

    def scalar(self, stmt):
        self.execute(stmt)
        return 0

    def one(self):
        return (0, None)

    def scalars(self):
        return self

    def all(self):
        return []

    __iter__ = lambda self: iter([])


def where(sql):
    return re.split(r" (?:GROUP|ORDER) BY | LIMIT ", sql.split(" WHERE ", 1)[1])[0]


@pytest.mark.parametrize("depth, job, index", [
    (events_repo.pending_depth, lambda db: events_repo.pending_event_ids(db, now=START, limit=1), "status = 'pending'"),
    (workflows_repo.due_depth, lambda db: workflows_repo.due_instances(db, now=START, limit=1), "status = 'running'"),
    # those that waited for a time too
    (workflows_repo.due_depth, lambda db: workflows_repo.due_instances(db, now=START, limit=1), "wake_at <= "),
    (tasks_repo.due_timers_depth, lambda db: tasks_repo.due_timers(db, now=START, limit=1), "status = 'open'"),
    (notifications_repo.due_depth,
     lambda db: notifications_repo.claim_due(db, now=START, limit=1, hold=timedelta(0)), "status IN ('pending', 'sending')"),
])
def test_each_count_is_of_what_its_job_takes(depth, job, index):
    db = Asked()
    assert depth(db, now=START) == (0, None)
    job(db)
    # taken by turns of the organisations, which puts the condition in subqueries
    counted, *taken = db.sql
    assert taken and all(where(counted) in sql for sql in taken) and index in where(counted)
    # a count and a time, and no other column
    assert re.match(r"SELECT count\((?:\*|DISTINCT workflow_tasks\.instance_id)\) AS \w+, min\((?:[\w.]+|CASE .+ END)\) AS \w+ FROM ", counted), counted


def test_failed_jobs_are_only_counted():
    db = Asked()
    assert repository.count_failed_since(db, START) == 0
    assert db.sql[0].startswith("SELECT count(*) AS count_1 FROM failed_jobs WHERE failed_jobs.failed_at >= ")


def test_an_instance_with_several_late_tasks_counts_once(office):  # noqa: F811
    """As the job takes it: once, whoever was asked."""
    people = [{"kind": "employee", "employee_id": i} for i in (3, 4, 6)]
    asked = start(office, asks(approval(*people, mode="all", deadline={"amount": 1, "clock": "calendar"})))
    office.later(hours=2)
    with database.system_session() as db:
        assert len(asked) == 3
        assert tasks_repo.due_timers_depth(db, now=office.now)[0] == len(deadlines.due(db)) == 1


def test_the_depths_on_real_rows(office):  # noqa: F811
    start(office, asks(approval(deadline={"amount": 1, "clock": "calendar", "remind_at_percent": None})))
    with database.system_session() as db:
        assert tasks_repo.due_timers_depth(db, now=office.now) == (0, None)
        office.later(hours=2)
        assert tasks_repo.due_timers_depth(db, now=office.now)[0] == len(deadlines.due(db)) == 1
        assert workflows_repo.due_depth(db, now=office.now) == (0, None)
        db.rollback()
    office.change(status="running")
    with database.system_session() as db:
        # an instance that runs isn't waiting for anybody: the other queue has it
        assert tasks_repo.due_timers_depth(db, now=office.now)[0] == 0
        assert workflows_repo.due_depth(db, now=office.now)[0] == len(engine.due(db)) == 1


def test_who_is_told_are_the_active_platform_admins():
    db = Asked()
    assert employees_repo.active_platform_admins(db) == []
    assert db.sql == [
        "SELECT employees.email, employees.preferred_locale FROM employees WHERE employees.is_platform_admin IS true "
        "AND employees.is_active IS true ORDER BY employees.id"
    ]


# --- the alert --------------------------------------------------------------------------------


def test_the_platform_admins_are_told_once_per_outage(store, clock, mail, log):
    heartbeat.finished(heartbeat.DEADLINES)
    tick(clock, 6)
    assert mail.messages == [] and errors(log) == []
    tick(clock, 30)
    assert [m.to for m in mail.messages] == ["ada@platform.test", "omar@platform.test"] and len(errors(log)) == 1
    # it runs again, and stops again
    heartbeat.finished(heartbeat.DEADLINES)
    tick(clock)
    assert ALERTED not in store.data
    clock.later(minutes=10)
    tick(clock, 5)
    assert len(mail.messages) == 4 and len(errors(log)) == 2


def test_a_long_outage_is_told_again(store, clock, mail):
    heartbeat.finished(heartbeat.DEADLINES)
    clock.later(minutes=10)
    tick(clock, 60)
    assert len(mail.messages) == 2
    clock.later(seconds=health.ALERT_AGAIN_SECONDS)
    tick(clock, 2)
    assert len(mail.messages) == 4


def test_after_a_first_deploy_nobody_is_told_at_once(store, clock, mail):
    tick(clock, 6)
    assert mail.messages == []
    tick(clock)
    assert len(mail.messages) == 2


def test_the_email_is_in_their_language_and_says_only_how_long(store, clock, mail, log):
    heartbeat.finished(heartbeat.DEADLINES)
    clock.later(minutes=7)
    tick(clock)
    english, arabic = mail.messages
    assert all("/health" in part for m in mail.messages for part in (m.text, m.html))  # the page with the numbers
    assert (english.channel, english.locale, arabic.locale) == ("email", "en", "ar")
    assert "background jobs are not running" in english.subject and "for 7 minutes" in english.text
    assert "المهام الخلفية متوقفة" in arabic.subject and 'dir="rtl"' in arabic.html
    # neither the other's address nor anything but the number
    assert "platform.test" not in english.text + english.html + arabic.text + arabic.html
    assert re.findall(r"\d+", english.text.split("http")[0]) == ["7"]
    [line] = errors(log)
    assert "has not finished for 7 minutes" in line and "platform.test" not in str(log)


def test_an_email_that_fails_fails_nothing_and_is_tried_again_sooner(store, clock, mail, log):
    heartbeat.finished(heartbeat.DEADLINES)
    clock.later(minutes=10)
    mail.broken = True
    tick(clock, 5)
    assert len(errors(log)) == 1
    mail.broken = False
    tick(clock, 5)
    assert len(mail.messages) == 2 and "ada@platform.test" not in str(log)


@pytest.mark.parametrize("fails", [True, False])
def test_a_slow_provider_neither_holds_the_tick_nor_sends_twice(store, clock, mail, monkeypatch, fails):
    assert health.SEND_MAX_SECONDS == 5
    monkeypatch.setattr(health, "SEND_MAX_SECONDS", 0.05)
    answers, calls = threading.Event(), []

    def slow(message):
        calls.append(message.to)
        assert answers.wait(10)
        if fails:
            raise messaging.MessagingError("too slow")

    monkeypatch.setattr(messaging, "send", slow)
    heartbeat.finished(heartbeat.DEADLINES)
    clock.later(minutes=10)
    began = time.monotonic()
    tick(clock)
    assert time.monotonic() - began < 2
    [sending] = [t for t in threading.enumerate() if t.name == "worker-alert"]
    # still on its way after the time a failed one is tried again
    clock.later(seconds=health.ALERT_RETRY_SECONDS)
    tick(clock, 5)
    assert calls == ["ada@platform.test"]
    answers.set()
    sending.join(10)
    assert calls == ["ada@platform.test", "omar@platform.test"]
    # sent: nobody is told again. Failed: only now does the wait for another try begin
    tick(clock)
    assert len(calls) == 2
    clock.later(seconds=health.ALERT_RETRY_SECONDS)
    tick(clock)
    for thread in [t for t in threading.enumerate() if t.name == "worker-alert"]:
        thread.join(10)
    assert len(calls) == (4 if fails else 2)


@pytest.mark.parametrize("trouble", ["down", "none", "no admins", "no email", "no database"])
def test_the_tick_goes_on_whatever_is_wrong(store, clock, mail, monkeypatch, log, trouble):
    heartbeat.finished(heartbeat.DEADLINES)
    clock.later(minutes=10)
    if trouble == "down":
        store.down = True
    if trouble == "none":
        monkeypatch.setattr(heartbeat, "get_redis", lambda: None)
    if trouble == "no admins":
        monkeypatch.setattr(employees_repo, "active_platform_admins", lambda db: [])
    if trouble == "no email":
        monkeypatch.setattr(messaging, "is_enabled", lambda channel: False)
    if trouble == "no database":
        monkeypatch.setattr(employees_repo, "active_platform_admins",
                            lambda db: (_ for _ in ()).throw(RuntimeError("password=secret")))
    tick(clock, 3)
    assert mail.messages == [] and "secret" not in str(log)
    # none at all isn't an outage; one that doesn't answer is, told in the log at each tick
    assert len(errors(log)) == {"none": 0, "down": 3}.get(trouble, 1)
    if trouble == "down":
        monkeypatch.setattr(RedisEnv, "JOBS_RUNNER", "inline")
        health.watch()  # the inline runner goes on without it
        assert len(errors(log)) == 3


def test_the_inline_tick_looks_after_its_jobs_ran(store, clock, mail, monkeypatch):
    """The first tick after a pause runs the job, so there is nothing to tell."""
    monkeypatch.setattr(RedisEnv, "JOBS_RUNNER", "inline")
    monkeypatch.setattr(inline, "get_redis", lambda: None)
    monkeypatch.setattr(inline, "_record_failure", lambda *a: None)
    monkeypatch.setattr(inline.time, "sleep", lambda s: None)
    monkeypatch.setattr(inline, "JOBS", {"d": Job(heartbeat.DEADLINES, lambda: 1, 60)})
    heartbeat.finished(heartbeat.DEADLINES)
    clock.later(hours=1)
    assert jobs_service.run_scheduled_jobs()["runner"] == "inline" and mail.messages == []
    # one that keeps failing is as late as one that doesn't run
    monkeypatch.setattr(inline, "JOBS", {"d": Job(heartbeat.DEADLINES, lambda: 1 / 0, 60)})
    clock.later(minutes=6)
    assert jobs_service.run_scheduled_jobs()["ran"][0]["ok"] is False and len(mail.messages) == 2


def test_nothing_in_an_answer_could_hold_more(client, store, queues):
    """The shapes themselves: a new field has to be added here."""
    from modules.jobs.dto import PulseRead, WorkerHealthRead

    assert set(PulseRead.model_fields) == {"ok", "deadlines_last_run_at"}
    assert set(WorkerHealthRead.model_fields) - set(PulseRead.model_fields) == {
        "runner", "checked_at", "deadlines_alert_after_seconds", "queues", "failed_jobs_24h",
    }
    text = json.dumps(client.get("/jobs/health", headers=PLATFORM).json())
    assert not re.search(r"organisation|error|traceback|args|payload", text)
