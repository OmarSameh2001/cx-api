from datetime import datetime
from typing import Any, Optional, Sequence

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from .model import OutboxEvent, ProcessedEvent


def add_event(db: Session, event: OutboxEvent) -> OutboxEvent:
    """Adds to the caller's transaction; the caller commits."""
    db.add(event)
    return event


def _due(now: datetime) -> tuple[Any, ...]:
    return OutboxEvent.status == "pending", OutboxEvent.available_at <= now


def pending_event_ids(db: Session, *, now: datetime, limit: int) -> list[int]:
    stmt = (
        select(OutboxEvent.id)
        .where(*_due(now))
        .order_by(OutboxEvent.available_at, OutboxEvent.id)
        .limit(limit)
    )
    return list(db.execute(stmt).scalars().all())


def pending_depth(db: Session, *, now: datetime) -> tuple[int, Optional[datetime]]:
    """How many events wait for the relay, and since when the first one does.
    Over every organisation: the caller passes a system session."""
    return tuple(db.execute(select(func.count(), func.min(OutboxEvent.available_at)).where(*_due(now))).one())


def lock_pending_event(
    db: Session, event_id: int, *, due_by: Optional[datetime] = None, attempt: Optional[int] = None,
) -> Optional[OutboxEvent]:
    """The event, locked for this transaction, unless another relay already
    holds it or it's no longer pending. `due_by`: nor if one has just claimed
    it, which pushes available_at back. `attempt`: nor if one has claimed it
    since that attempt."""
    stmt = select(OutboxEvent).where(OutboxEvent.id == event_id, OutboxEvent.status == "pending")
    if due_by is not None:
        stmt = stmt.where(OutboxEvent.available_at <= due_by)
    if attempt is not None:
        stmt = stmt.where(OutboxEvent.attempts == attempt)
    return db.execute(stmt.with_for_update(skip_locked=True)).scalar_one_or_none()


def processed_handlers(db: Session, event_id: int) -> set[str]:
    stmt = select(ProcessedEvent.handler).where(ProcessedEvent.event_id == event_id)
    return set(db.execute(stmt).scalars().all())


def mark_processed(db: Session, event_id: int, handler: str) -> None:
    db.add(ProcessedEvent(event_id=event_id, handler=handler))
    db.flush()


def delete_finished_before(db: Session, cutoff: datetime) -> int:
    """Deletes handled events (their processed_events rows go with them).
    Failed ones stay, to be replayed."""
    result = db.execute(
        delete(OutboxEvent).where(OutboxEvent.status == "done", OutboxEvent.processed_at < cutoff)
    )
    db.commit()
    return result.rowcount or 0


def failed_events(db: Session, event_ids: Optional[Sequence[int]] = None) -> list[OutboxEvent]:
    stmt = select(OutboxEvent).where(OutboxEvent.status == "failed").order_by(OutboxEvent.id)
    if event_ids is not None:
        stmt = stmt.where(OutboxEvent.id.in_(event_ids))
    return list(db.execute(stmt).scalars().all())


def replay_failed(db: Session, event_ids: Optional[Sequence[int]] = None, *, now: datetime) -> int:
    stmt = update(OutboxEvent).where(OutboxEvent.status == "failed")
    if event_ids is not None:
        stmt = stmt.where(OutboxEvent.id.in_(event_ids))
    result = db.execute(stmt.values(status="pending", attempts=0, available_at=now, processed_at=None))
    db.commit()
    return result.rowcount or 0
