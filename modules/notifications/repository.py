from datetime import date, datetime, timedelta
from typing import Any, Optional, Sequence

from sqlalchemy import String, and_, case, cast, delete, func, or_, select, update
from sqlalchemy.orm import Session

from common import turns
from modules.employees.model import Employee
from modules.organisations.model import Organisation

from .model import Notification, NotificationDelivery


def add(db: Session, rows: Sequence[object]) -> None:
    for row in rows:
        db.add(row)


def recipients(db: Session, *, organisation_id: int, employee_ids: Sequence[int]) -> list[Employee]:
    """The organisation's active employees among `employee_ids`."""
    if not employee_ids:
        return []
    stmt = select(Employee).where(
        Employee.id.in_(list(employee_ids)),
        Employee.organisation_id == organisation_id,
        Employee.is_active.is_(True),
    )
    return list(db.execute(stmt).scalars().all())


def told_since(
    db: Session, *, organisation_id: int, employee_ids: Sequence[int], template: str, since: datetime,
    params: dict[str, Optional[int | str]],
) -> set[int]:
    """Which of these employees got a message of this template since then, with
    these parameters among its own (None: without it)."""
    if not employee_ids:
        return set()
    stmt = select(Notification.recipient_id).where(
        Notification.organisation_id == organisation_id, Notification.recipient_id.in_(list(employee_ids)),
        Notification.template == template, Notification.created_at >= since,
    )
    for name, value in params.items():
        # compared as text, as retention does
        stored = cast(Notification.params[name].as_string(), String)
        stmt = stmt.where(stored.is_(None) if value is None else stored == str(value))
    return set(db.execute(stmt).scalars().all())


# --- in-app -----------------------------------------------------------------------


def list_for(
    db: Session, *, recipient_id: int, before_id: Optional[int], limit: int, unread_only: bool
) -> list[Notification]:
    stmt = select(Notification).where(Notification.recipient_id == recipient_id)
    if unread_only:
        stmt = stmt.where(Notification.read_at.is_(None))
    if before_id is not None:
        stmt = stmt.where(Notification.id < before_id)
    return list(db.execute(stmt.order_by(Notification.id.desc()).limit(limit)).scalars().all())


def unread_count(db: Session, *, recipient_id: int) -> int:
    stmt = select(func.count()).select_from(Notification).where(
        Notification.recipient_id == recipient_id, Notification.read_at.is_(None)
    )
    return int(db.execute(stmt).scalar_one())


def mark_read(db: Session, *, recipient_id: int, at: datetime, ids: Optional[Sequence[int]] = None) -> int:
    stmt = (
        update(Notification)
        .where(Notification.recipient_id == recipient_id, Notification.read_at.is_(None))
        .values(read_at=at)
        .execution_options(synchronize_session=False)
    )
    if ids is not None:
        stmt = stmt.where(Notification.id.in_(list(ids)))
    return db.execute(stmt).rowcount or 0


def mark_unread(db: Session, *, recipient_id: int, notification_id: int) -> int:
    stmt = (
        update(Notification)
        .where(Notification.recipient_id == recipient_id, Notification.id == notification_id)
        .values(read_at=None)
        .execution_options(synchronize_session=False)
    )
    return db.execute(stmt).rowcount or 0


def responses_that_name_their_sender(
    db: Session, *, organisation_id: int, submission_ids: Sequence[int]
) -> set[int]:
    """Which of these responses of the organisation may still be said to be
    somebody's: not one whose form is anonymous now, that was anonymised or
    that is gone."""
    from modules.submissions.model import Submission
    from modules.submissions.repository import sender_may_be_told

    if not submission_ids:
        return set()
    stmt = select(Submission.id).where(
        Submission.id.in_(list(submission_ids)), Submission.organisation_id == organisation_id,
        Submission.anonymised_at.is_(None), sender_may_be_told(),
    )
    return set(db.execute(stmt).scalars().all())


# --- deliveries -------------------------------------------------------------------


def skip_due_of_ended_subscriptions(db: Session, *, today) -> int:
    """Marks pending deliveries of organisations whose subscription has ended
    as skipped, so nothing is sent for them (and nothing piles up to go out
    in a burst if they renew). Returns how many."""
    ended = select(Organisation.id).where(
        Organisation.subscription_end.is_not(None), Organisation.subscription_end < today,
    )
    result = db.execute(
        update(NotificationDelivery)
        .where(
            NotificationDelivery.status == "pending",
            NotificationDelivery.organisation_id.in_(ended),
        )
        .values(status="skipped", last_error="subscription_expired")
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0


def _due(now: datetime) -> tuple[Any, ...]:
    return NotificationDelivery.status.in_(("pending", "sending")), NotificationDelivery.next_attempt_at <= now


def due_depth(db: Session, *, now: datetime) -> tuple[int, Optional[datetime]]:
    """How many deliveries are due and not sent, and since when the first one
    is. Over every organisation: the caller passes a system session."""
    stmt = select(func.count(), func.min(NotificationDelivery.next_attempt_at)).where(*_due(now))
    return tuple(db.execute(stmt).one())


def claim_due(db: Session, *, now: datetime, limit: int, hold: timedelta) -> list[NotificationDelivery]:
    """Takes up to `limit` deliveries that are due: pending ones, and ones
    left "sending" by a worker that died (their hold ran out). The
    organisations take turns, each with its longest due first. They become
    "sending" until `now + hold`; SKIP LOCKED keeps two workers apart."""
    ids = turns.due_ids(db, NotificationDelivery, NotificationDelivery.next_attempt_at, _due(now), limit=limit)
    if not ids:
        return []
    # still due, now that they are locked: another worker may have had them since
    stmt = (
        select(NotificationDelivery)
        .where(NotificationDelivery.id.in_(ids), *_due(now))
        .with_for_update(skip_locked=True)
    )
    found = {row.id: row for row in db.execute(stmt).scalars()}
    rows = [found[i] for i in ids if i in found]
    for row in rows:
        row.was_due_at = row.next_attempt_at
        row.status = "sending"
        row.attempts = (row.attempts or 0) + 1
        row.next_attempt_at = now + hold
    return rows


def release(db: Session, claimed: Sequence[tuple[int, datetime]], *, held_until: datetime) -> int:
    """Gives back deliveries claimed until `held_until` that nobody began to
    send, as (id, when it was due): as if they had never been claimed, so they
    keep their place. One that another worker has claimed since is its own."""
    if not claimed:
        return 0
    result = db.execute(
        update(NotificationDelivery)
        .where(
            NotificationDelivery.id.in_([i for i, _ in claimed]), NotificationDelivery.status == "sending",
            NotificationDelivery.next_attempt_at == held_until,
        )
        .values(
            status="pending", attempts=NotificationDelivery.attempts - 1,
            next_attempt_at=case(dict(claimed), value=NotificationDelivery.id),
        )
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0


def skip_pending(db: Session, delivery_id: int) -> bool:
    """Marks a delivery nobody has started sending as skipped; False otherwise."""
    result = db.execute(
        update(NotificationDelivery)
        .where(NotificationDelivery.id == delivery_id, NotificationDelivery.status == "pending")
        .values(status="skipped")
        .execution_options(synchronize_session=False)
    )
    return bool(result.rowcount)


def deliveries_for(db: Session, notification_ids: Sequence[int]) -> list[NotificationDelivery]:
    if not notification_ids:
        return []
    stmt = select(NotificationDelivery).where(NotificationDelivery.notification_id.in_(list(notification_ids)))
    return list(db.execute(stmt).scalars().all())


# --- retention ---------------------------------------------------------------------


def purge(db: Session, *, read_before: datetime, unread_before: datetime, deliveries_before: datetime) -> dict[str, int]:
    deliveries = db.execute(
        delete(NotificationDelivery)
        .where(
            NotificationDelivery.created_at < deliveries_before,
            NotificationDelivery.status.in_(("sent", "failed", "skipped")),
        )
        .execution_options(synchronize_session=False)
    ).rowcount or 0
    notifications = db.execute(
        delete(Notification)
        .where(or_(
            and_(Notification.read_at.is_not(None), Notification.created_at < read_before),
            Notification.created_at < unread_before,
        ))
        .execution_options(synchronize_session=False)
    ).rowcount or 0
    return {"notifications": notifications, "deliveries": deliveries}


def count_recent_to(
    db: Session, *, organisation_id: int, template: str, address: str, since: datetime,
) -> int:
    """Messages of one template queued to one address of one organisation
    since `since`: the rate limit of mail anyone can trigger (receipts)."""
    stmt = select(func.count()).select_from(NotificationDelivery).where(
        NotificationDelivery.organisation_id == organisation_id,
        NotificationDelivery.template == template,
        func.lower(NotificationDelivery.address) == address.lower(),
        NotificationDelivery.created_at >= since,
    )
    return db.execute(stmt).scalar_one()
