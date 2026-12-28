"""Event outbox: emit() inside the data's transaction, relay() afterwards.

emit() only adds a row to the caller's session; the caller's own commit
saves the data and the event together. The relay (a background job) hands
each pending event to its registered handlers, one after the other:

- each handler's changes are committed with its processed_events row before
  the next one runs, so a handler that succeeded is never run again for that
  event, and one that takes the process down loses nobody else's work;
- a handler that fails is retried on a later run with backoff; after
  EVENTS_MAX_ATTEMPTS the event is marked failed and logged to failed_jobs;
- the attempt is saved before the handlers run, so one that takes the process
  down counts as failed too and can't hold up the events behind it;
- rows are locked with SKIP LOCKED, so two relays never take the same event;
- failed events are kept until replay_failed() queues them again, or until the
  response they are about is deleted or anonymised (modules/retention).
"""

import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Sequence

from loguru import logger
from sqlalchemy.orm import Session

from common.db_scope import organisation_scope
from common.events.registry import Handler, handlers_for
from config import EventsEnv
from modules.jobs import service as jobs_service

from . import repository
from .model import EVENT_TYPES, OutboxEvent

_MAX_ERROR = 2000


def _now() -> datetime:
    return datetime.now(timezone.utc)


def emit(
    db: Session,
    event_type: str,
    *,
    aggregate_type: str,
    aggregate_id: int,
    organisation_id: Optional[int],
    payload: Optional[dict[str, Any]] = None,
) -> OutboxEvent:
    """Records an event in the caller's transaction. Does not commit."""
    if event_type not in EVENT_TYPES:
        raise ValueError(f"unknown event type {event_type!r}")
    if aggregate_id is None:
        raise ValueError("aggregate_id is required: flush before emitting")
    event = OutboxEvent(
        event_type=event_type,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        organisation_id=organisation_id,
        payload=payload or {},
    )
    return repository.add_event(db, event)


def _backoff(attempts: int) -> timedelta:
    seconds = min(60 * 2 ** (attempts - 1), EventsEnv.EVENTS_RETRY_BACKOFF_MAX_SECONDS)
    return timedelta(seconds=seconds)


def _claim(db: Session, event: OutboxEvent) -> Optional[OutboxEvent]:
    """Counts this attempt and pushes the event back, in a commit of its own:
    if a handler takes the process down, both are already saved.

    None when the event is no longer ours: see _commit."""
    event.attempts += 1
    event.available_at = _now() + _backoff(event.attempts)
    return _commit(db, event)


def _commit(db: Session, event: OutboxEvent) -> Optional[OutboxEvent]:
    """Saves what is done so far and goes on with the event.

    The commit lets go of the event's lock, so it's taken again. In between,
    other relays find the event not due. If this process stalled for so long
    that one did take it, the attempts have moved on and it's theirs: None."""
    event_id, attempt = event.id, event.attempts
    db.commit()
    return repository.lock_pending_event(db, event_id, attempt=attempt)


def _unfinished(db: Session, event: OutboxEvent) -> dict[str, Handler]:
    finished = repository.processed_handlers(db, event.id)
    return {name: fn for name, fn in handlers_for(event.event_type).items() if name not in finished}


def _process(db: Session, event: OutboxEvent) -> Optional[list[tuple[str, BaseException]]]:
    """Runs the handlers that haven't finished for this event yet, saving each
    one's work before the next. Returns the errors of those that failed, or
    None when another relay has taken the event meanwhile."""
    errors: list[tuple[str, BaseException]] = []
    for name, fn in _unfinished(db, event).items():
        try:
            with db.begin_nested():
                fn(db, event)
                repository.mark_processed(db, event.id, name)
        except Exception as exc:
            logger.warning("event {} ({}): handler {} failed: {!r}", event.id, event.event_type, name, exc)
            errors.append((name, exc))
            continue
        # expired by the commit, and read again with the lock
        if _commit(db, event) is None:
            return None
    return errors


def relay(db: Session) -> dict[str, int]:
    started = time.monotonic()
    counts = {"done": 0, "retrying": 0, "failed": 0, "skipped": 0}
    ids = repository.pending_event_ids(db, now=_now(), limit=EventsEnv.EVENTS_RELAY_BATCH_SIZE)
    db.rollback()  # end the read; each event gets its own transaction

    for event_id in ids:
        if time.monotonic() - started > EventsEnv.EVENTS_RELAY_MAX_SECONDS:
            break  # the rest wait for the next run
        event = repository.lock_pending_event(db, event_id, due_by=_now())
        # out of attempts but still pending: the last one never came back
        crashed = event is not None and event.attempts >= EventsEnv.EVENTS_MAX_ATTEMPTS
        if event is not None and not crashed:
            event = _claim(db, event)
        errors: Optional[list[tuple[str, BaseException]]] = None
        if crashed:
            stopped = RuntimeError("the process stopped before the last attempt finished")
            errors = [(name, stopped) for name in _unfinished(db, event)]
        elif event is not None:
            with organisation_scope(db, event.organisation_id):
                errors = _process(db, event)
        if event is None or errors is None:
            # another relay's: it counts what becomes of it
            db.rollback()
            counts["skipped"] += 1
            continue

        now = _now()
        given_up: list[tuple[str, BaseException]] = []
        if not errors:
            event.status = "done"
            event.processed_at = now
            counts["done"] += 1
        else:
            event.last_error = "; ".join(f"{n}: {type(e).__name__}: {e}" for n, e in errors)[:_MAX_ERROR]
            if event.attempts >= EventsEnv.EVENTS_MAX_ATTEMPTS:
                event.status = "failed"
                event.processed_at = now
                given_up = errors
                counts["failed"] += 1
            else:
                event.available_at = now + _backoff(event.attempts)
                counts["retrying"] += 1
        event_type, attempts = event.event_type, event.attempts
        db.commit()

        for name, exc in given_up:
            jobs_service.record_failure(
                db,
                task_id=f"event-{event_id}",
                task_name=f"event:{event_type}:{name}",
                args=(event_id,),
                kwargs={},
                retries=attempts,
                error=exc,
                traceback=None,
            )
    return counts


def failed_events(db: Session, event_ids: Optional[Sequence[int]] = None) -> list[OutboxEvent]:
    """The events given up on: all of them, or those among `event_ids`."""
    return repository.failed_events(db, event_ids)


def unfinished_handlers(db: Session, event: OutboxEvent) -> list[str]:
    """What a replay of this event would run, handlers added since included."""
    finished = repository.processed_handlers(db, event.id)
    return [name for name in handlers_for(event.event_type) if name not in finished]


def replay_failed(db: Session, event_ids: Optional[Sequence[int]] = None) -> int:
    """Queues failed events again (all, or those among `event_ids`) with all
    their attempts back, for the next relay run. Handlers that had finished
    are not run again. Returns how many."""
    return repository.replay_failed(db, event_ids, now=_now())


def purge_old_events(db: Session) -> int:
    """Deletes events handled long ago. Failed ones are kept: see replay_failed."""
    cutoff = _now() - timedelta(days=EventsEnv.EVENTS_RETENTION_DAYS)
    return repository.delete_finished_before(db, cutoff)
