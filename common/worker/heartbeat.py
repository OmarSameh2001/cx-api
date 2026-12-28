"""When the scheduler, the worker and each job were last heard of (T3.7.6), so
that somebody else can tell that one stopped: a worker that is down can't say so
itself.

One hash in Redis, "jobs:runs", for the health page and the outside monitor, with
a time for each of:

  scheduler     when it last came: the tick, or Beat when the jobs run on Celery
  worker        when the Celery worker last took the small job made for this
  done:<job>    when the job last finished without an error
  failed:<job>  when it last failed for good, its retries used up
  since         when the hash was first looked at; what counts for the others until they come

And three small keys for each job that is watched, next to the runner's
own "jobs","due" ones:

  jobs:done:<job>     when it last finished without an error
  jobs:since:<job>    when it was first looked for and had not run; what counts until it has
  jobs:alerted:<job>  that somebody was told, for this outage

Without Redis, or while it can't be reached, nothing is known. The two are told
apart (`Pulse.reachable`): without Redis there is no worker, and one whose Redis
can't be reached gets no jobs either.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from loguru import logger

from common.services.redis_client import get_redis, key as redis_key

DEADLINES = "workflows.deadlines"
WATCHED = frozenset({DEADLINES})  # those whose lateness people are told of
# Beat sends it and the worker takes it (celery_app.py, tasks.py)
WORKER = "jobs.heartbeat"
# how often the scheduler comes: the cron job's tick, and Beat with WORKER
SCHEDULER_SECONDS = 60


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class Pulse:
    last: Optional[datetime]  # None: not known to have run
    since: Optional[datetime]  # the last run, else when it was first looked for. None: unknown
    reachable: bool = True  # False: there is a Redis, and it doesn't answer

    def silent_for(self, now: datetime) -> float:
        """Seconds without a run, as far as is known."""
        return (now - self.since).total_seconds() if self.since is not None else 0.0


UNKNOWN = Pulse(None, None)
UNREACHABLE = Pulse(None, None, reachable=False)


def _unavailable(what: str, exc: Exception) -> None:
    # not the error's text, which can hold the address of the server
    logger.warning("jobs: {} ({})", what, type(exc).__name__)


def _runs_key() -> str:
    return redis_key("jobs", "runs")


def _write_down(what: str) -> None:
    """Never raises: a job, a tick or Beat doesn't fail over this."""
    try:
        client = get_redis()
        if client is not None:
            client.hset(_runs_key(), what, str(int(_now().timestamp())))
    except Exception as exc:
        _unavailable("a run could not be written down", exc)


def scheduler_came() -> None:
    _write_down("scheduler")


def worker_alive() -> None:
    _write_down("worker")


def failed(job: str) -> None:
    """Both runners call it when a job has used up its retries."""
    _write_down(f"failed:{job}")


def finished(job: str) -> None:
    """Both runners call it after each job that went well."""
    _write_down(f"done:{job}")
    if job not in WATCHED:
        return
    try:
        client = get_redis()
        if client is not None:
            client.set(redis_key("jobs", "done", job), str(int(_now().timestamp())))
            # should Redis drop the first key later, it counts from then
            client.delete(redis_key("jobs", "since", job))
    except Exception as exc:
        _unavailable("the last run could not be written down", exc)


def _time(raw: Optional[bytes]) -> Optional[datetime]:
    return datetime.fromtimestamp(float(raw), timezone.utc) if raw is not None else None


@dataclass(frozen=True)
class Runs:
    """The hash. With no Redis (`set_up`) or one that doesn't answer
    (`reachable`) nothing is known."""

    since: Optional[datetime] = None
    scheduler: Optional[datetime] = None
    worker: Optional[datetime] = None
    done: dict[str, datetime] = field(default_factory=dict)
    failed: dict[str, datetime] = field(default_factory=dict)
    set_up: bool = True
    reachable: bool = True

    @property
    def known(self) -> bool:
        return self.set_up and self.reachable

    def late(self, last: Optional[datetime], every_seconds: float, now: datetime) -> bool:
        """Whether something that comes every so often hasn't for too long. What
        never came yet has as long as any other time, from the first look."""
        since = last or self.since
        return since is not None and (now - since).total_seconds() > late_after(every_seconds)


def late_after(every_seconds: float) -> float:
    return max(3 * every_seconds, 300)


def runs() -> Runs:
    try:
        client = get_redis()
        if client is None:
            return Runs(set_up=False)
        raw = {name.decode(): at for name, at in client.hgetall(_runs_key()).items()}
        if "since" not in raw:
            client.hsetnx(_runs_key(), "since", str(int(_now().timestamp())))
            raw["since"] = client.hget(_runs_key(), "since")
    except Exception as exc:
        _unavailable("the last runs are unknown", exc)
        return Runs(reachable=False)

    def of(kind: str) -> dict[str, datetime]:
        return {name.removeprefix(kind): _time(at) for name, at in raw.items() if name.startswith(kind)}

    return Runs(
        since=_time(raw["since"]), scheduler=_time(raw.get("scheduler")), worker=_time(raw.get("worker")),
        done=of("done:"), failed=of("failed:"),
    )


def pulse(job: str) -> Pulse:
    try:
        client = get_redis()
        if client is None:
            return UNKNOWN
        last = _time(client.get(redis_key("jobs", "done", job)))
        if last is not None:
            return Pulse(last, last)
        # never yet: after a first deploy it gets as long as any other time
        since = redis_key("jobs", "since", job)
        client.set(since, str(int(_now().timestamp())), nx=True)
        return Pulse(None, _time(client.get(since)))
    except Exception as exc:
        _unavailable("the last run is unknown", exc)
        return UNREACHABLE


def claim_alert(job: str, *, seconds: int) -> bool:
    """True for the one who tells people about this outage. After `seconds`
    it is somebody's turn again. False when Redis can't say: nobody is told
    over and over."""
    try:
        client = get_redis()
        return client is not None and bool(client.set(redis_key("jobs", "alerted", job), "1", nx=True, ex=seconds))
    except Exception as exc:
        _unavailable("whether anybody was alerted is unknown", exc)
        return False


def retry_alert(job: str, *, seconds: int) -> None:
    """Nobody could be told: somebody tries again after `seconds`."""
    try:
        client = get_redis()
        if client is not None:
            client.expire(redis_key("jobs", "alerted", job), seconds)
    except Exception as exc:
        _unavailable("the alert is not tried again soon", exc)


def clear_alert(job: str) -> None:
    """It runs again: the next outage is a new one."""
    try:
        client = get_redis()
        if client is not None:
            client.delete(redis_key("jobs", "alerted", job))
    except Exception as exc:
        _unavailable("the last alert could not be cleared", exc)
