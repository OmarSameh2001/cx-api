"""Answers of charts kept in Redis for a few minutes (T4.7.6).

What is kept are the rows as the database gave them: numbers, days, options
and ids, never a name. Who may ask is decided before, on every request, and
names are read after, so nothing here stands in for a permission.

An answer is found by the statement itself with all its values: the
organisation, the caller's units and every filter are in it, so two people
share one only when the database would be asked the very same. What isn't in
the statement but decides what may be told (which forms are anonymous) is
added to it (`state`).

Each organisation has a token, and an answer counts only while it has the one
it was made under. Clearing is another token: after an event of a response or
a workflow's step (handlers.py), and right after responses are erased. The
token is read before the database is, so an answer worked out while something
changed is never taken for a new one.

Redis also holds the queue of jobs and the rate limits, so what is kept has a
limit in all and per organisation. Without Redis every chart is worked out.
"""

import hashlib
import json
import secrets
import time
from typing import Any, Optional

import redis
from loguru import logger
from sqlalchemy.dialects import postgresql

from common.services.redis_client import get_redis, key as redis_key
from config import DashboardsEnv

_TOKEN_SECONDS = 86_400
# after Redis didn't answer, it isn't asked for this long: each try may wait
_REST_SECONDS = 30
_resting_until = 0.0


def _client() -> Optional[redis.Redis]:
    if DashboardsEnv.DASHBOARD_CACHE_SECONDS <= 0 or time.monotonic() < _resting_until:
        return None
    return get_redis()


def _rest(exc: Exception) -> None:
    global _resting_until
    _resting_until = time.monotonic() + _REST_SECONDS
    logger.warning("dashboards: no answers are kept for a while ({})", type(exc).__name__)


def is_on() -> bool:
    return _client() is not None


def _token_key(organisation_id: int) -> str:
    return redis_key("dashboards", "token", str(organisation_id))


def _fingerprint(organisation_id: int, statement: Any, state: Any) -> str:
    compiled = statement.compile(dialect=postgresql.dialect())
    # repr: 1 and "1" are two values
    values = sorted((name, repr(value)) for name, value in compiled.params.items())
    return hashlib.sha256(repr((organisation_id, str(compiled), values, state)).encode("utf-8")).hexdigest()


class Place:
    """Where the answer to one statement is, or will be, kept."""

    def __init__(self, organisation_id: int, statement: Any, state: Any):
        self.organisation_id = organisation_id
        self.rows: Optional[list[dict[str, Any]]] = None
        self._token: Optional[str] = None
        client = _client()
        if client is None:
            return
        self._key = redis_key(
            "dashboards", "rows", str(organisation_id), _fingerprint(organisation_id, statement, state),
        )
        try:
            token, kept = client.mget(_token_key(organisation_id), self._key)
            if token is None:
                # two at once: both go on with the first one's
                pipe = client.pipeline()
                pipe.set(_token_key(organisation_id), secrets.token_hex(8), nx=True, ex=_TOKEN_SECONDS)
                pipe.get(_token_key(organisation_id))
                token = pipe.execute()[1]
        except redis.RedisError as exc:
            return _rest(exc)
        if token is None:
            return
        self._token = token.decode()
        if kept is not None:
            found = json.loads(kept)
            if found["token"] == self._token and found["organisation_id"] == organisation_id:
                self.rows = found["rows"]

    def keep(self, rows: list[dict[str, Any]]) -> None:
        client = _client()
        if client is None or self._token is None:
            return
        text = json.dumps({"token": self._token, "organisation_id": self.organisation_id, "rows": rows})
        size, seconds = len(text.encode("utf-8")), DashboardsEnv.DASHBOARD_CACHE_SECONDS
        if size > DashboardsEnv.DASHBOARD_CACHE_ANSWER_BYTES:
            return
        # an answer is gone after `seconds`, so at most two of these spans are kept at once
        span = str(int(time.time() // seconds))
        in_all = redis_key("dashboards", "bytes", span)
        own = redis_key("dashboards", "bytes", span, str(self.organisation_id))
        try:
            most = DashboardsEnv.DASHBOARD_CACHE_BYTES
            # their own first: what they may not keep isn't taken from the others
            for counter, limit in ((own, most // 4), (in_all, most)):
                pipe = client.pipeline()
                pipe.incrby(counter, size)
                pipe.expire(counter, seconds * 2)
                if pipe.execute()[0] > limit:
                    return
            client.set(self._key, text, ex=seconds)
        except redis.RedisError as exc:
            _rest(exc)


def clear(organisation_id: int) -> None:
    """Nothing kept for the organisation counts any more. Call it once the
    change is committed: before, the old answer could be kept again."""
    if DashboardsEnv.DASHBOARD_CACHE_SECONDS <= 0:
        return
    client = get_redis()  # also while resting: this is the one that matters
    if client is None:
        return
    try:
        client.set(_token_key(organisation_id), secrets.token_hex(8), ex=_TOKEN_SECONDS)
    except redis.RedisError as exc:
        # what is kept is gone by itself after DASHBOARD_CACHE_SECONDS
        _rest(exc)
