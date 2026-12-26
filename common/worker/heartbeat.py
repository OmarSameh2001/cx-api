"""When a scheduled job last finished (T3.7.6), so that somebody else can tell
that it stopped: a worker that is down can't say so itself.

Three small keys in Redis for each job that is watched, next to the runner's
own "jobs","due" ones:

  jobs:done:<job>     when it last finished without an error
  jobs:since:<job>    when it was first looked for and had not run; what counts until it has
  jobs:alerted:<job>  that somebody was told, for this outage

Without Redis, or while it can't be reached, nothing is known. The two are told
apart (`Pulse.reachable`): without Redis there is no worker, and one whose Redis
can't be reached gets no jobs either.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from loguru import logger

from common.services.redis_client import get_redis, key as redis_key

DEADLINES = "workflows.deadlines"
WATCHED = frozenset({DEADLINES})  # only these are written down: Redis is small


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


def finished(job: str) -> None:
    """Both runners call it after each job that went well. Never raises: a job
    that is done doesn't fail over this."""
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
