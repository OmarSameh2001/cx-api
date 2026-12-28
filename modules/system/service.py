"""The health page: what works and what doesn't, for platform admins.

It is read when something is broken, so nothing broken may break it, slow it
down or be reported as fine: every part that asks another service does so in a
thread of its own and has CHECK_SECONDS. One that doesn't answer by then, or
fails, is a check with a status, and what can't be known is never "ok".

The answer holds states, times and counts, over every organisation. It never
says whose they are, and a failure is written to the log by its type only.
"""

import os
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Optional

from loguru import logger

import db as database
from common.services import messaging
from common.services.storage import StorageError, get_storage
from common.services.text_scoring import embeddings
from common.worker import heartbeat
from common.worker.registry import JOBS
from config import AuthEnv, ConnectorsEnv, EventsEnv, LogEnv, NotificationsEnv, RedisEnv, SSOEnv, WorkflowsEnv
from modules.events import repository as events_repository
from modules.jobs import repository as jobs_repository
from modules.notifications import repository as notifications_repository
from modules.workflow_tasks import repository as tasks_repository
from modules.workflows import repository as workflows_repository

from . import repository
from .dto import CheckRead, FailedJobRead, JobHealthRead, QueueRead, SystemHealthRead

# the services are asked at the same time, so the page takes about this long at most
CHECK_SECONDS = 4
# refreshing the page asks nobody again sooner than this
CACHE_SECONDS = 5
SLOW_MS = 1000
MAX_FAILED_JOBS = 20
ROOT = Path(database.__file__).parent

Found = dict[str, Any]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _runner() -> str:
    return "celery" if RedisEnv.JOBS_RUNNER == "celery" else "inline"


# --- asking the services, each in its own thread -------------------------------------


def _took(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


def _ask_redis(found: Found) -> None:
    started = time.monotonic()
    found["runs"] = heartbeat.runs()
    found["latency_ms"] = _took(started)


def _ask_database(found: Found) -> None:
    """As the API's ordinary requests do, with their login."""
    with database.engine.connect() as connection:
        repository.limit_time(connection, CHECK_SECONDS * 1000)
        started = time.monotonic()
        repository.ping(connection)
        found["latency_ms"] = _took(started)
        found["login"] = repository.login(connection)


def _ask_system_database(found: Found) -> None:
    # not the request's own session: this thread may outlive the request
    with database.system_session() as db:
        repository.limit_time(db, CHECK_SECONDS * 1000)
        repository.ping(db)
        found["answers"] = True
        now, day_ago = _now(), _now() - timedelta(hours=24)
        for name, read in {
            "revisions": lambda: repository.database_revisions(db),
            "events": lambda: events_repository.pending_depth(db, now=now),
            "workflow_steps": lambda: workflows_repository.due_depth(db, now=now),
            "deadlines": lambda: tasks_repository.due_timers_depth(db, now=now),
            "deliveries": lambda: notifications_repository.due_depth(db, now=now),
            "failed_jobs": lambda: jobs_repository.failed_by_name(db, day_ago, limit=MAX_FAILED_JOBS),
            "stopped": lambda: repository.stopped_workflows_since(db, day_ago),
            "waiting": lambda: repository.waiting_workflows(db),
        }.items():
            try:
                found[name] = read()
            except Exception as exc:  # the others may still be counted
                logger.warning("system health: {} could not be read ({})", name, type(exc).__name__)
                found["incomplete"] = True
                db.rollback()
                repository.limit_time(db, CHECK_SECONDS * 1000)
        found["complete"] = "incomplete" not in found


def _ask_storage(found: Found) -> None:
    try:
        storage = get_storage()
    except StorageError:
        found["not_set_up"] = True
        return
    storage.head("health/none", content_type="image/png")  # that it isn't there is an answer too
    found["answers"] = True


_PARTS: dict[str, Callable[[Found], None]] = {
    "redis": _ask_redis, "database": _ask_database, "system_database": _ask_system_database, "storage": _ask_storage,
}
_asking: dict[str, threading.Thread] = {}


def _ask(name: str, found: Found) -> None:
    try:
        _PARTS[name](found)
    except Exception as exc:
        # never its text, which can hold an address, a login or a value
        logger.warning("system health: {} failed ({})", name, type(exc).__name__)
        found["failed"] = True


def _ask_all() -> dict[str, Found]:
    found: dict[str, Found] = {name: {} for name in _PARTS}
    for name in _PARTS:
        # one that still waits for its last answer isn't asked again, or they would pile up
        if name in _asking and _asking[name].is_alive():
            continue
        _asking[name] = threading.Thread(target=_ask, args=(name, found[name]), name=f"health-{name}", daemon=True)
        _asking[name].start()
    ends = time.monotonic() + CHECK_SECONDS
    for thread in list(_asking.values()):
        thread.join(max(0.0, ends - time.monotonic()))
    # copies: a thread that is late goes on writing into its own
    return {name: dict(values) for name, values in found.items()}


def _why(found: Found) -> str:
    return "failed" if found.get("failed") or found.get("incomplete") else "timeout"


# --- jobs ----------------------------------------------------------------------------


def _heard_of(key: str, last: Optional[datetime], runs: heartbeat.Runs, now: datetime) -> CheckRead:
    """The scheduler or the worker, which should come every minute."""
    def check(status: str, code: Optional[str]) -> CheckRead:
        return CheckRead(key=key, group="jobs", status=status, code=code, data={"last_at": last})

    if not runs.known:
        return check("warning", "unknown")
    late = runs.late(last, heartbeat.SCHEDULER_SECONDS, now)
    if last is None:
        return check("down" if late else "warning", "never")
    return check("down", "late") if late else check("ok", None)


def _job_checks(runs: heartbeat.Runs, now: datetime) -> list[CheckRead]:
    if _runner() == "inline":
        worker = CheckRead(key="worker", group="jobs", status="off")
    else:
        # a busy worker may leave its heartbeat waiting, but it ends jobs
        seen = [t for t in (runs.worker, *runs.done.values(), *runs.failed.values()) if t is not None]
        worker = _heard_of("worker", max(seen, default=None), runs, now)
    return [_heard_of("scheduler", runs.scheduler, runs, now), worker]


def _jobs(runs: heartbeat.Runs, now: datetime) -> tuple[list[JobHealthRead], bool]:
    """The scheduled jobs, and whether any of them is in trouble."""
    jobs, trouble = [], False
    for job in JOBS.values():
        every = job.every_seconds
        if every is None:
            continue
        done, failed = runs.done.get(job.name), runs.failed.get(job.name)
        fails = failed is not None and (done is None or failed > done)
        if every <= 0:
            status = "off"
        elif not runs.known:
            status = "unknown"  # the redis and scheduler checks say so
        elif done is None:
            status = "never"
            trouble = trouble or fails or runs.late(None, every, now)
        # a job that runs often makes up for a failure soon; a daily one doesn't
        elif runs.late(done, every, now) or (fails and heartbeat.late_after(every) > 300):
            status, trouble = "late", True
        else:
            status = "ok"
        jobs.append(JobHealthRead(name=job.name, every_seconds=every, last_run_at=done, status=status))
    return jobs, trouble


def _queues(found: Found, now: datetime) -> list[QueueRead]:
    queues = []
    for name, every in (
        ("events", EventsEnv.EVENTS_RELAY_SECONDS),
        ("workflow_steps", WorkflowsEnv.WORKFLOWS_RUN_SECONDS),
        ("deadlines", WorkflowsEnv.WORKFLOWS_DEADLINE_SECONDS),
        ("deliveries", NotificationsEnv.NOTIFICATIONS_DELIVER_SECONDS),
    ):
        if name not in found:
            continue
        depth, oldest = found[name]
        lag = max(0, int((now - oldest).total_seconds())) if oldest is not None else None
        late = lag is not None and lag > heartbeat.late_after(every)
        queues.append(QueueRead(name=name, depth=depth, lag_seconds=lag, status="warning" if late else "ok"))
    return queues


# --- services ------------------------------------------------------------------------


def _service(key: str, status: str, code: Optional[str] = None, **data: Any) -> CheckRead:
    return CheckRead(key=key, group="services", status=status, code=code, data=data)


def _database_check(found: Found) -> CheckRead:
    latency = found.get("latency_ms")
    if latency is None:
        return _service("database", "down", _why(found))
    slow = latency > SLOW_MS
    return _service("database", "warning" if slow else "ok", "slow" if slow else None, latency_ms=latency)


def _system_database_check(found: Found) -> CheckRead:
    if not found.get("answers"):
        return _service("system_database", "down", _why(found))
    if not found.get("complete"):
        return _service("system_database", "warning", "incomplete")  # some counts are missing below
    return _service("system_database", "ok")


def _redis_check(found: Found) -> CheckRead:
    runs: Optional[heartbeat.Runs] = found.get("runs")
    if runs is None:
        return _service("redis", "down", _why(found))
    if not runs.set_up:
        # each instance then counts its own rate limits, and nobody knows whether the jobs run
        needed = AuthEnv.IS_PRODUCTION or _runner() == "celery"
        return _service("redis", "warning" if needed else "off", "not_set_up")
    if not runs.reachable:
        return _service("redis", "down", "failed")
    slow = found["latency_ms"] > SLOW_MS
    return _service("redis", "warning" if slow else "ok", "slow" if slow else None, latency_ms=found["latency_ms"])


def _storage_check(found: Found) -> CheckRead:
    if found.get("not_set_up"):
        return _service("storage", "warning", "not_set_up")
    if not found.get("answers"):
        return _service("storage", "down", _why(found))
    return _service("storage", "ok")


# of this process: the worker, and another instance of the API, load their own
_MODEL: dict[str, tuple[str, Optional[str]]] = {
    "off": ("off", None),
    "ready": ("ok", None),
    "loading": ("ok", "loading"),
    "not_loaded": ("ok", "not_loaded"),  # the first written answer loads it
    "stuck": ("warning", "loading_slowly"),
    "failed": ("warning", "load_failed"),
}


# --- channels ------------------------------------------------------------------------


def _channel_check(channel: str) -> CheckRead:
    configured, known = messaging.configured(channel), messaging.available(channel)[channel]
    # only names we know: a mistyped setting could hold anything
    providers = [name for name in configured if name in known]
    if not configured:
        status, code = "off", None
    elif len(providers) < len(configured):
        status, code = "warning", "unknown_provider"
    elif set(providers) == {"log"}:
        status, code = "warning", "log_only"
    else:
        status, code = "ok", None
    return CheckRead(key=channel, group="channels", status=status, code=code, data={"providers": providers})


# --- deployment ----------------------------------------------------------------------


def _deployment(key: str, status: str, code: Optional[str] = None, **data: Any) -> CheckRead:
    return CheckRead(key=key, group="deployment", status=status, code=code, data=data)


def _row_level_security_check(found: Found) -> CheckRead:
    login: Optional[repository.Login] = found.get("login")
    if login is None:
        return _deployment("row_level_security", "down", _why(found))
    if login.ignores_policies or login.owned:
        return _deployment("row_level_security", "down", "bypassed")
    if not login.secured:
        return _deployment("row_level_security", "down", "no_policies")
    return _deployment("row_level_security", "ok")


@lru_cache(maxsize=1)
def _migrations() -> tuple[frozenset[str], frozenset[str]]:
    """The newest migrations in this code, and all of them."""
    from alembic.script import ScriptDirectory

    scripts = ScriptDirectory(str(ROOT / "migrations"))
    return frozenset(scripts.get_heads()), frozenset(s.revision for s in scripts.walk_revisions())


def _migrations_check(found: Found) -> CheckRead:
    try:
        heads, known = _migrations()
    except Exception as exc:  # a deployment without the migrations' files
        logger.warning("system health: the migrations could not be read ({})", type(exc).__name__)
        heads, known = frozenset(), frozenset()
    current: Optional[list[str]] = found.get("revisions")
    data = {"current": ", ".join(current) if current else None, "expected": ", ".join(sorted(heads)) or None}
    if not found.get("answers"):
        return _deployment("migrations", "warning", _why(found), **data)
    if "revisions" not in found:
        return _deployment("migrations", "warning", _why(found), **data)
    if current is None:  # the table is its owner's, and nobody gave this login a look at it
        return _deployment("migrations", "warning", "cannot_read", **data)
    if not current or not heads:
        return _deployment("migrations", "warning", "unknown", **data)
    if set(current) == heads:
        return _deployment("migrations", "ok", **data)
    if set(current) <= known:
        return _deployment("migrations", "down", "behind", **data)
    return _deployment("migrations", "warning", "ahead", **data)  # the database is newer than this code


def _settings_issues() -> list[str]:
    """What isn't safe in production, whatever this server takes itself for."""
    app_url = os.getenv("APP_URL", "").strip()
    log_only = any(_channel_check(c).code == "log_only" for c in messaging.CHANNELS)
    return [code for code, wrong in (
        ("default_jwt_secret", AuthEnv.JWT_SECRET == AuthEnv.DEFAULT_JWT_SECRET),
        ("short_jwt_secret", bool(AuthEnv.secret_problems()) and AuthEnv.JWT_SECRET != AuthEnv.DEFAULT_JWT_SECRET),
        ("insecure_cookies", not AuthEnv.COOKIE_SECURE),
        ("open_docs", not AuthEnv.IS_PRODUCTION),  # main.py
        ("private_urls_allowed", ConnectorsEnv.CONNECTORS_ALLOW_PRIVATE_URLS),
        ("insecure_sso_urls", SSOEnv.SSO_ALLOW_INSECURE_URLS),
        ("log_only_channels", log_only),
        ("log_local_variables", LogEnv.LOG_LOCAL_VARIABLES),
        ("missing_app_url", not app_url or "://localhost" in app_url or "://127.0.0.1" in app_url),
    ) if wrong]


def _settings_check() -> CheckRead:
    issues = _settings_issues()
    return _deployment(
        "production_settings", "warning" if issues else "ok", "insecure" if issues else None, issues=issues,
    )


# --- all of it -----------------------------------------------------------------------


def _worst(statuses: list[str]) -> str:
    return next((status for status in ("down", "warning") if status in statuses), "ok")


def _read() -> SystemHealthRead:
    found = _ask_all()
    now = _now()
    # one that didn't answer in time is as good as unreachable
    runs: heartbeat.Runs = found["redis"].get("runs") or heartbeat.Runs(reachable=False)
    system = found["system_database"]
    model_status, model_code = _MODEL[embeddings.state()]
    checks = [
        *_job_checks(runs, now),
        _database_check(found["database"]),
        _system_database_check(system),
        _redis_check(found["redis"]),
        _storage_check(found["storage"]),
        _service("grading_model", model_status, model_code),
        *(_channel_check(channel) for channel in messaging.CHANNELS),
        _row_level_security_check(found["database"]),
        _migrations_check(system),
        _settings_check(),
    ]
    jobs, trouble = _jobs(runs, now)
    queues = _queues(system, now)
    return SystemHealthRead(
        checked_at=now,
        status=_worst([
            *(c.status for c in checks), *(q.status for q in queues), "warning" if trouble else "ok",
        ]),
        runner=_runner(),
        checks=checks,
        jobs=jobs,
        queues=queues,
        failed_jobs=[
            FailedJobRead(name=name, count=count, last_at=last_at)
            for name, count, last_at in system.get("failed_jobs", ())
        ],
        stopped_workflows_24h=system.get("stopped"),
        waiting_workflows=system.get("waiting"),
    )


_lock = threading.Lock()
_last: Optional[tuple[float, SystemHealthRead]] = None


def read() -> SystemHealthRead:
    global _last
    with _lock:  # those who ask meanwhile get the same answer
        if _last is None or time.monotonic() - _last[0] > CACHE_SECONDS:
            health = _read()
            _last = (time.monotonic(), health)
        return _last[1]
