"""The health page (M3 check): GET /system/health tells the truth when things are
broken, says nothing about anybody's data, and never hangs or fails itself."""

import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import db as database
from common.services import storage as storage_mod
from common.services.storage import StorageError
from common.services.text_scoring import embeddings
from common.worker import heartbeat
from common.worker.registry import JOBS
from config import AuthEnv, ConnectorsEnv, RedisEnv, SSOEnv
from modules.events import repository as events_repo
from modules.jobs import repository as jobs_repo
from modules.jobs import service as jobs_service
from modules.notifications import repository as notifications_repo
from modules.system import repository, service
from modules.workflow_tasks import repository as tasks_repo
from modules.workflows import repository as workflows_repo
from tests.conftest import employee_token
from tests.test_worker_health_e37 import Asked, FakeRedis

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
SCHEDULED = [name for name, job in JOBS.items() if job.every_seconds]
SECRET = "postgres://cx_app:hunter2@db.internal"
HEAD = next(iter(service._migrations()[0]))


class Connection:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def world(monkeypatch, client):
    """A server where all is well, in production, with jobs on Celery."""
    clock = SimpleNamespace(now=NOW)
    world = SimpleNamespace(
        clock=clock, redis=FakeRedis(clock), login=repository.Login(False, 30, 0), revisions=[HEAD], model="ready",
        depths={"events": (0, None), "steps": (0, None), "timers": (0, None), "messages": (0, None)},
        failed=[], broken=set(), slow={}, asked=[],
    )

    def answer(name, value):
        def read(*args, **kwargs):
            world.asked.append(name)
            if name in world.slow:
                world.slow[name].wait(10)
            if name in world.broken:
                raise RuntimeError(f"{name} at {SECRET}: Acme's answer was X")
            return value()

        return read

    monkeypatch.setattr(service, "CHECK_SECONDS", 1)
    monkeypatch.setattr(service, "_last", None)
    monkeypatch.setattr(service, "_asking", {})
    for module in (service, heartbeat):
        monkeypatch.setattr(module, "_now", lambda: clock.now)
    monkeypatch.setattr(heartbeat, "get_redis", lambda: world.redis)
    monkeypatch.setattr(database, "engine", SimpleNamespace(connect=answer("database", Connection)))
    monkeypatch.setattr(repository, "limit_time", lambda db, ms: None)
    monkeypatch.setattr(repository, "ping", lambda db: answer(
        "ping" if isinstance(db, Connection) else "system", lambda: None)())
    monkeypatch.setattr(repository, "login", answer("login", lambda: world.login))
    monkeypatch.setattr(repository, "database_revisions", answer("revisions", lambda: world.revisions))
    monkeypatch.setattr(repository, "stopped_workflows_since", answer("stopped", lambda: 2))
    monkeypatch.setattr(repository, "waiting_workflows", answer("waiting", lambda: 7))
    monkeypatch.setattr(events_repo, "pending_depth", answer("events", lambda: world.depths["events"]))
    monkeypatch.setattr(workflows_repo, "due_depth", answer("steps", lambda: world.depths["steps"]))
    monkeypatch.setattr(tasks_repo, "due_timers_depth", answer("timers", lambda: world.depths["timers"]))
    monkeypatch.setattr(notifications_repo, "due_depth", answer("messages", lambda: world.depths["messages"]))
    monkeypatch.setattr(jobs_repo, "failed_by_name", answer("failed", lambda: world.failed))
    storage_mod.set_storage_for_tests("s3", SimpleNamespace(head=answer("storage", lambda: None)))
    monkeypatch.setattr("config.FilesEnv.STORAGE_PROVIDER", "s3")
    monkeypatch.setattr(embeddings, "state", lambda: world.model)

    monkeypatch.setattr(RedisEnv, "JOBS_RUNNER", "celery")
    monkeypatch.setattr(AuthEnv, "JWT_SECRET", "a-long-and-private-secret-of-this-server")
    monkeypatch.setattr(AuthEnv, "COOKIE_SECURE", True)
    monkeypatch.setattr(AuthEnv, "IS_PRODUCTION", True)
    monkeypatch.setattr(ConnectorsEnv, "CONNECTORS_ALLOW_PRIVATE_URLS", False)
    monkeypatch.setattr(SSOEnv, "SSO_ALLOW_INSECURE_URLS", False)
    monkeypatch.setenv("APP_URL", "https://app.acme.test")
    for channel in ("SMS", "WHATSAPP", "SLACK", "TEAMS"):
        monkeypatch.delenv(f"{channel}_PROVIDERS", raising=False)
    monkeypatch.setenv("EMAIL_PROVIDERS", "resend,smtp")

    def everything_runs(*but):
        if "scheduler" not in but:
            heartbeat.scheduler_came()
        if "worker" not in but:
            heartbeat.worker_alive()
        for name in SCHEDULED:
            if name not in but:
                heartbeat.finished(name)

    def look(refresh=True):
        if refresh:
            service._last = None
        # signed here, with the secret of the moment
        res = client.get("/system/health", headers=employee_token(id=6, is_platform_admin=True))
        assert res.status_code == 200, res.text
        assert "hunter2" not in res.text and "Acme" not in res.text
        body = res.json()
        body["check"] = {c["key"]: c for c in body["checks"]}
        body["job"] = {j["name"]: j for j in body["jobs"]}
        return body

    world.run, world.look = everything_runs, look
    everything_runs()
    yield world
    for event in world.slow.values():
        event.set()
    storage_mod.reset_storage_for_tests()


def of(body, key):
    return body["check"][key]["status"], body["check"][key]["code"]


def test_all_is_well(world):
    body = world.look()
    assert set(body) - {"check", "job"} == {
        "checked_at", "status", "runner", "checks", "jobs", "queues", "failed_jobs", "stopped_workflows_24h",
        "waiting_workflows",
    }
    assert (body["status"], body["runner"], datetime.fromisoformat(body["checked_at"])) == ("ok", "celery", NOW)
    assert [(c["group"], c["key"], c["status"]) for c in body["checks"]] == [
        ("jobs", "scheduler", "ok"), ("jobs", "worker", "ok"),
        ("services", "database", "ok"), ("services", "system_database", "ok"), ("services", "redis", "ok"),
        ("services", "storage", "ok"), ("services", "grading_model", "ok"),
        ("channels", "email", "ok"), ("channels", "sms", "off"), ("channels", "whatsapp", "off"),
        ("channels", "slack", "off"), ("channels", "teams", "off"),
        ("deployment", "row_level_security", "ok"), ("deployment", "migrations", "ok"),
        ("deployment", "production_settings", "ok"),
    ]
    assert all(set(c) == {"key", "group", "status", "code", "data"} and c["code"] is None for c in body["checks"])
    assert body["check"]["database"]["data"]["latency_ms"] >= 0
    assert body["check"]["email"]["data"] == {"providers": ["resend", "smtp"]}
    assert body["check"]["migrations"]["data"] == {"current": HEAD, "expected": HEAD}
    assert {j["status"] for j in body["jobs"]} == {"ok"} and [j["name"] for j in body["jobs"]] == SCHEDULED
    assert set(body["jobs"][0]) == {"name", "every_seconds", "last_run_at", "status"}
    assert body["queues"] == [
        {"name": n, "depth": 0, "lag_seconds": None, "status": "ok"}
        for n in ("events", "workflow_steps", "deadlines", "deliveries")
    ]
    assert (body["failed_jobs"], body["stopped_workflows_24h"], body["waiting_workflows"]) == ([], 2, 7)


def test_only_platform_admins_read_it(world, client):
    world.asked.clear()
    for headers in (employee_token(is_admin=True, permissions=["organisation:read"]), employee_token(organisation_id=20)):
        res = client.get("/system/health", headers=headers)
        assert (res.status_code, res.json()["error"]) == (403, "auth.platform_admin_required")
    assert client.get("/system/health").status_code == 401
    assert world.asked == []


# --- the jobs ----------------------------------------------------------------------------


def later(world, **delta):
    world.clock.now += timedelta(**delta)


def test_beat_stopped(world):
    later(world, seconds=301)
    world.run("scheduler")
    body = world.look()
    assert of(body, "scheduler") == ("down", "late") and of(body, "worker") == ("ok", None)
    assert datetime.fromisoformat(body["check"]["scheduler"]["data"]["last_at"]) == NOW
    assert body["status"] == "down"


def test_the_worker_is_down(world):
    later(world, seconds=301)
    heartbeat.scheduler_came()
    body = world.look()
    assert of(body, "scheduler") == ("ok", None) and of(body, "worker") == ("down", "late")
    # what runs every minute is late; what runs once a day isn't yet
    assert body["job"]["events.relay"]["status"] == "late" and body["job"]["audit.purge"]["status"] == "ok"


def test_a_busy_worker_is_not_down(world):
    """Its small job waited too long and expired, but another one ended."""
    later(world, seconds=301)
    world.run("worker")
    assert of(world.look(), "worker") == ("ok", None)


def test_the_tick_stopped(world, monkeypatch):
    monkeypatch.setattr(RedisEnv, "JOBS_RUNNER", "inline")
    body = world.look()
    assert body["runner"] == "inline" and body["check"]["worker"]["status"] == "off" and body["status"] == "ok"
    later(world, seconds=301)
    body = world.look()
    assert of(body, "scheduler") == ("down", "late") and body["status"] == "down"


def test_the_inline_tick_is_written_down_and_celery_s_is_not(world, monkeypatch):
    """With Celery it's Beat that schedules: the tick then only looks."""
    monkeypatch.setattr("common.worker.inline.run_due_jobs", lambda: SimpleNamespace(ran=[], not_due=[]))
    monkeypatch.setattr("modules.jobs.health.watch", lambda: None)
    later(world, minutes=2)
    jobs_service.run_scheduled_jobs()
    assert heartbeat.runs().scheduler == NOW
    monkeypatch.setattr(RedisEnv, "JOBS_RUNNER", "inline")
    jobs_service.run_scheduled_jobs()
    assert heartbeat.runs().scheduler == world.clock.now


def test_a_job_that_runs_but_keeps_failing(world):
    for _ in range(6):
        later(world, minutes=1)
        world.run("events.relay")
        heartbeat.failed("events.relay")
    world.failed = [("events.relay", 6, world.clock.now)]
    body = world.look()
    assert body["job"]["events.relay"]["status"] == "late" and body["status"] == "warning"
    assert datetime.fromisoformat(body["job"]["events.relay"]["last_run_at"]) == NOW
    assert body["failed_jobs"][0]["name"] == "events.relay" and body["failed_jobs"][0]["count"] == 6


def test_a_daily_job_that_failed_is_not_ok_until_tomorrow(world):
    later(world, minutes=1)
    heartbeat.failed("audit.purge")
    heartbeat.failed("events.relay")  # this one runs again in a minute
    body = world.look()
    assert (body["job"]["audit.purge"]["status"], body["job"]["events.relay"]["status"]) == ("late", "ok")
    assert body["status"] == "warning"


def test_what_never_ran_gets_its_time_after_a_first_deploy(world):
    world.redis.runs.clear()
    body = world.look()
    assert of(body, "scheduler") == of(body, "worker") == ("warning", "never")
    assert {j["status"] for j in body["jobs"]} == {"never"} and body["jobs"][0]["last_run_at"] is None
    later(world, seconds=301)
    body = world.look()
    assert of(body, "scheduler") == of(body, "worker") == ("down", "never")


def test_a_job_that_never_ended_well(world):
    world.redis.runs.pop(b"done:audit.purge")
    body = world.look()
    assert (body["job"]["audit.purge"]["status"], body["status"]) == ("never", "ok")  # it has three days
    heartbeat.failed("audit.purge")
    body = world.look()
    assert (body["job"]["audit.purge"]["status"], body["status"]) == ("never", "warning")


def test_a_job_that_is_switched_off(world, monkeypatch):
    from common.worker.registry import Job

    monkeypatch.setattr(service, "JOBS", {"a": Job("a", print, 0), "b": Job("b", print)})
    assert world.look()["jobs"] == [{"name": "a", "every_seconds": 0, "last_run_at": None, "status": "off"}]


# --- Redis -------------------------------------------------------------------------------


@pytest.mark.parametrize("runner", ["inline", "celery"])
def test_redis_does_not_answer(world, monkeypatch, runner):
    monkeypatch.setattr(RedisEnv, "JOBS_RUNNER", runner)
    world.redis.down = True
    body = world.look()
    assert of(body, "redis") == ("down", "failed") and body["status"] == "down"
    assert of(body, "scheduler") == ("warning", "unknown")
    assert {j["status"] for j in body["jobs"]} == {"unknown"}


@pytest.mark.parametrize("runner, production, status", [
    ("inline", True, "warning"), ("inline", False, "off"), ("celery", False, "warning"),
])
def test_there_is_no_redis(world, monkeypatch, runner, production, status):
    monkeypatch.setattr(heartbeat, "get_redis", lambda: None)
    monkeypatch.setattr(RedisEnv, "JOBS_RUNNER", runner)
    monkeypatch.setattr(AuthEnv, "IS_PRODUCTION", production)
    body = world.look()
    assert of(body, "redis") == (status, "not_set_up") and of(body, "scheduler") == ("warning", "unknown")
    assert {j["status"] for j in body["jobs"]} == {"unknown"} and body["status"] == "warning"


# --- the queues ----------------------------------------------------------------------------


def test_a_queue_that_waits_too_long(world):
    world.depths["events"] = (120, NOW - timedelta(seconds=301))
    world.depths["messages"] = (3, NOW - timedelta(seconds=300))
    body = world.look()
    assert body["queues"][0] == {"name": "events", "depth": 120, "lag_seconds": 301, "status": "warning"}
    assert body["queues"][3] == {"name": "deliveries", "depth": 3, "lag_seconds": 300, "status": "ok"}
    assert body["status"] == "warning"


# --- services that fail or hang ----------------------------------------------------------------


@pytest.mark.parametrize("name, key, others", [
    ("database", "database", ["row_level_security"]), ("system", "system_database", []), ("storage", "storage", []),
])
@pytest.mark.parametrize("how", ["broken", "slow"])
def test_a_service_that_is_down_is_a_status(world, name, key, others, how):
    if how == "broken":
        world.broken.add(name)
    else:
        world.slow[name] = threading.Event()
    began = time.monotonic()
    body = world.look()
    assert time.monotonic() - began < 3
    for each in [key, *others]:
        assert of(body, each) == ("down", "failed" if how == "broken" else "timeout")
    assert body["status"] == "down"
    # the others were asked and answered
    assert body["check"]["redis"]["status"] == "ok"
    if key == "system_database":
        assert (body["queues"], body["failed_jobs"]) == ([], [])
        # not 0: nobody counted
        assert body["stopped_workflows_24h"] is None and body["waiting_workflows"] is None
        assert body["check"]["migrations"]["status"] == "warning"


def test_one_that_hangs_is_not_asked_again_and_again(world):
    world.slow["storage"] = threading.Event()
    for _ in range(3):
        assert of(world.look(), "storage") == ("down", "timeout")
    assert world.asked.count("storage") == 1
    world.slow.pop("storage").set()
    service._asking["storage"].join(5)
    assert of(world.look(), "storage") == ("ok", None)


@pytest.mark.parametrize("part", ["events", "timers", "failed", "stopped", "revisions"])
def test_one_count_that_fails_leaves_the_others(world, part):
    world.broken.add(part)
    body = world.look()
    assert of(body, "system_database") == ("warning", "incomplete") and body["waiting_workflows"] == 7
    if part == "revisions":
        assert of(body, "migrations") == ("warning", "failed")
    assert len(body["queues"]) == (3 if part in ("events", "timers") else 4)


def test_storage_that_is_not_set_up(world, monkeypatch):
    def none(name=None):
        raise StorageError("S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY must be set")

    monkeypatch.setattr(service, "get_storage", none)
    assert of(world.look(), "storage") == ("warning", "not_set_up")


@pytest.mark.parametrize("state, status, code", [
    ("off", "off", None), ("loading", "ok", "loading"), ("not_loaded", "ok", "not_loaded"),
    ("stuck", "warning", "loading_slowly"), ("failed", "warning", "load_failed"),
])
def test_the_grading_model(world, state, status, code):
    world.model = state
    assert of(world.look(), "grading_model") == (status, code)


# --- channels ------------------------------------------------------------------------------------


@pytest.mark.parametrize("value, status, code, providers", [
    ("log", "warning", "log_only", ["log"]), ("smtp,log", "ok", None, ["smtp", "log"]),
    ("", "off", None, []), ("rsend", "warning", "unknown_provider", []),
    ("smtp,SG.a-key-in-the-wrong-place", "warning", "unknown_provider", ["smtp"]),
])
def test_a_channel(world, monkeypatch, value, status, code, providers):
    monkeypatch.setenv("EMAIL_PROVIDERS", value)
    body = world.look()
    assert of(body, "email") == (status, code)
    assert body["check"]["email"]["data"] == {"providers": providers}
    issues = body["check"]["production_settings"]["data"]["issues"]
    assert issues == (["log_only_channels"] if code == "log_only" else [])


# --- the deployment -------------------------------------------------------------------------------


@pytest.mark.parametrize("login, status, code", [
    ((True, 30, 0), "down", "bypassed"),  # a superuser, or BYPASSRLS
    ((False, 30, 30), "down", "bypassed"),  # the tables' owner
    ((False, 30, 1), "down", "bypassed"),
    ((False, 0, 0), "down", "no_policies"),
    ((False, 30, 0), "ok", None),
])
def test_a_login_that_ignores_the_policies(world, login, status, code):
    world.login = repository.Login(*login)
    body = world.look()
    assert of(body, "row_level_security") == (status, code) and body["status"] == status


@pytest.mark.parametrize("current, status, code", [
    (["5c6d7e8f9a0b"], "down", "behind"), (["ffffffffffff"], "warning", "ahead"),
    (None, "warning", "cannot_read"), ([], "warning", "unknown"),
])
def test_the_database_and_the_code_differ(world, current, status, code):
    world.revisions = current
    body = world.look()
    assert of(body, "migrations") == (status, code)
    assert body["check"]["migrations"]["data"] == {"current": current[0] if current else None, "expected": HEAD}


def test_settings_that_are_not_safe_are_named_and_never_shown(world, monkeypatch):
    monkeypatch.setattr(AuthEnv, "JWT_SECRET", AuthEnv.DEFAULT_JWT_SECRET)
    monkeypatch.setattr(AuthEnv, "IS_PRODUCTION", False)
    monkeypatch.setattr(AuthEnv, "COOKIE_SECURE", False)
    monkeypatch.setattr(ConnectorsEnv, "CONNECTORS_ALLOW_PRIVATE_URLS", True)
    monkeypatch.setattr(SSOEnv, "SSO_ALLOW_INSECURE_URLS", True)
    monkeypatch.setattr("config.LogEnv.LOG_LOCAL_VARIABLES", True)
    monkeypatch.setenv("SMS_PROVIDERS", "log")
    monkeypatch.delenv("APP_URL")
    body = world.look()
    assert of(body, "production_settings") == ("warning", "insecure")
    assert body["check"]["production_settings"]["data"] == {"issues": [
        "default_jwt_secret", "insecure_cookies", "open_docs", "private_urls_allowed", "insecure_sso_urls",
        "log_only_channels", "log_local_variables", "missing_app_url",
    ]}
    assert AuthEnv.DEFAULT_JWT_SECRET not in json.dumps(body)
    monkeypatch.setattr(AuthEnv, "JWT_SECRET", "short")
    assert "short_jwt_secret" in world.look()["check"]["production_settings"]["data"]["issues"]


# --- all of it ------------------------------------------------------------------------------------------


def test_refreshing_asks_nobody_again(world, monkeypatch):
    world.look()
    asked = len(world.asked)
    for _ in range(5):
        world.look(refresh=False)
    assert len(world.asked) == asked
    monkeypatch.setattr(service, "CACHE_SECONDS", -1)
    world.look(refresh=False)
    assert len(world.asked) > asked


def test_people_who_ask_together_get_one_answer(world):
    threads = [threading.Thread(target=service.read) for _ in range(5)]
    service._last = None
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert world.asked.count("storage") == 1


def test_a_failure_is_logged_without_its_text(world):
    from loguru import logger

    lines = []
    sink = logger.add(lines.append, format="{message}{exception}")
    try:
        world.broken |= {"database", "storage", "events"}
        world.look()
    finally:
        logger.remove(sink)
    text = "".join(lines)
    assert text.count("RuntimeError") == 3 and "hunter2" not in text and "Acme" not in text


def test_the_queries_only_count():
    db = Asked()
    assert jobs_repo.failed_by_name(db, NOW, limit=20) == []
    assert repository.stopped_workflows_since(db, NOW) == repository.waiting_workflows(db) == 0
    failed, stopped, waiting = db.sql
    assert re.match(r"SELECT failed_jobs\.task_name, count\(\*\) AS \w+, max\(failed_jobs\.failed_at\) AS \w+ FROM ", failed)
    assert "GROUP BY failed_jobs.task_name" in failed and failed.endswith("LIMIT 20")
    assert "workflow_instances.status = 'failed' AND workflow_instances.finished_at >= " in stopped
    assert waiting.endswith("WHERE workflow_instances.status = 'waiting'")
    assert all(sql.startswith("SELECT count(*) AS count_1 FROM workflow_instances") for sql in (stopped, waiting))
