"""Heavy work, a few at a time: exports, imports, checks and simulations.

Each holds one of the threads that every request shares, and most of them a
database connection (db.py has 10). Rate limits say how many a minute, not how
many at once: ten exports together stop every organisation. So here each kind
has a few, one organisation only some of those, and all kinds together fewer
than there are connections. Refused at once when they are taken, as to wait for
one would hold a thread just the same.

Counted in this process, like the connections."""

from contextlib import contextmanager
from threading import Lock
from typing import Iterator, Literal, Optional

from fastapi import status

from common.errors import AppError
from common.rate_limit import enforce

Kind = Literal["export", "import", "check", "simulation"]

# kind: (of one organisation, of all)
LIMITS: dict[str, tuple[int, int]] = {"export": (1, 2), "import": (1, 2), "check": (2, 4), "simulation": (1, 3)}
PER_ORGANISATION = 3
IN_ALL = 6

_running: dict[tuple[int, str], int] = {}
_lock = Lock()


def _is_full(organisation_id: int, kind: str) -> bool:
    """Called with the lock held."""
    own, every = LIMITS[kind]
    return (
        _running.get((organisation_id, kind), 0) >= own
        or sum(n for (_, k), n in _running.items() if k == kind) >= every
        or sum(n for (o, _), n in _running.items() if o == organisation_id) >= PER_ORGANISATION
        or sum(_running.values()) >= IN_ALL
    )


@contextmanager
def turn(organisation_id: int, kind: Kind, *, rate: Optional[tuple[str, int]] = None) -> Iterator[None]:
    """`rate`: (key, how many a minute) for rate_limit.enforce. It is asked once
    the turn is taken: it waits for Redis, and the request already holds a
    database connection, so many at once would use those up by asking."""
    key = (organisation_id, kind)
    with _lock:
        if _is_full(organisation_id, kind):
            raise AppError(status.HTTP_503_SERVICE_UNAVAILABLE, "common.busy", headers={"Retry-After": "5"})
        _running[key] = _running.get(key, 0) + 1
    try:
        if rate is not None:
            enforce(*rate, 60)
        yield
    finally:
        with _lock:
            _running[key] -= 1
            if not _running[key]:
                del _running[key]
