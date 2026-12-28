"""Notifications (E1.9): in-app, and messages on other channels sent by the
worker.

Other modules notify people inside their own transaction:

    from modules.notifications import service as notifications
    notifications.notify(
        db, organisation_id=org, recipient_ids=[manager_id], template="task.assigned",
        params={"task": "Call the customer back", "due": "Thursday"}, link="/tasks/12",
        channels=("in_app", "email"),
    )
    db.commit()

That adds an in-app notification and an email delivery per person. The
`notifications.deliver` job sends due deliveries through
common.services.messaging, retrying failures with backoff. Channels with no
provider configured are skipped when notifying, so nothing is queued that
can never be sent.
"""

import importlib
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional, Sequence

from loguru import logger
from sqlalchemy.orm import Session, object_session

from common.db_scope import organisation_scope
from common.errors import AppError
from common.services import messaging
from config import NotificationsEnv as Env
from modules.auth.dto import EmployeePrincipal

from modules.subscriptions import policy as subscription_policy

from . import repository, templates
from .dto import (
    ChannelInfo, ChannelResult, ChannelsInfo, MarkedRead, NotificationPage, NotificationRead, TestRequest,
    TestResult,
)
from .model import DELIVERY_CHANNELS, Notification, NotificationDelivery

_MAX_ERROR = 500
SLACK_ADDRESS = "organisation-slack"  # what a Slack delivery stores instead of the webhook
TEAMS_ADDRESS = "organisation-teams"  # the same for Teams
# channels that post once to the organisation's own channel, not per person
_SHARED = {"slack": SLACK_ADDRESS, "teams": TEAMS_ADDRESS}
# the template that names who sent a response, and the one that doesn't
NAMES_SENDER, NAMES_NOBODY = "submission.received", "submission.received_anonymous"
_RESPONSE_LINK = re.compile(r"/submissions/([0-9]{1,18})")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _default_locale() -> str:
    return templates.locale_or_default(Env.NOTIFICATIONS_DEFAULT_LOCALE, "en")


def _address(channel: str, employee) -> Optional[str]:
    if channel == "email":
        return employee.email or None
    if channel in ("sms", "whatsapp"):
        return employee.phone or None
    return None


# --- notifying ----------------------------------------------------------------------


def notify(
    db: Session,
    *,
    organisation_id: int,
    recipient_ids: Sequence[int],
    template: str,
    params: Optional[dict[str, Any]] = None,
    link: Optional[str] = None,
    channels: Iterable[str] = ("in_app",),
    locale: Optional[str] = None,
    without_people: bool = False,
) -> tuple[list[Notification], list[NotificationDelivery]]:
    """Notifies the organisation's active employees among `recipient_ids`
    on each channel. Slack and Teams go once to the organisation's channel,
    not per person, and only when there is someone to notify, unless
    `without_people`. Does not commit."""
    if not templates.exists(template):
        raise ValueError(f"unknown notification template {template!r}: add it to templates.py")
    channels = list(dict.fromkeys(channels))
    unknown = set(channels) - {"in_app", *DELIVERY_CHANNELS}
    if unknown:
        raise ValueError(f"unknown channels: {sorted(unknown)}")
    explicit_locale = locale is not None
    locale = templates.locale_or_default(locale, _default_locale())
    people = repository.recipients(db, organisation_id=organisation_id, employee_ids=recipient_ids)

    in_app: dict[int, Notification] = {}
    if "in_app" in channels:
        for person in people:
            in_app[person.id] = Notification(
                organisation_id=organisation_id, recipient_id=person.id, template=template,
                params=params or None, link=link, created_at=_now(),
            )
        repository.add(db, list(in_app.values()))
        if in_app and any(c in DELIVERY_CHANNELS for c in channels):
            db.flush()  # deliveries point at their notification

    def delivery(channel: str, address: str, person=None) -> NotificationDelivery:
        note = in_app.get(person.id) if person is not None else None
        return NotificationDelivery(
            organisation_id=organisation_id, notification_id=note.id if note else None,
            recipient_id=person.id if person is not None else None, channel=channel, address=address,
            template=template, params=params or None, link=link, status="pending",
            # the language the person chose, else the one asked for
            locale=templates.locale_or_default(getattr(person, "preferred_locale", None), locale)
            if person is not None and not explicit_locale else locale,
            attempts=0, next_attempt_at=_now(), created_at=_now(),
        )

    deliveries: list[NotificationDelivery] = []
    for channel in channels:
        if channel == "in_app" or not messaging.is_enabled(channel):
            continue
        if channel in _SHARED:
            # the organisation's own channel, never one the platform shares:
            # that would show one organisation's alerts to every other
            target = _shared_destination(db, channel, organisation_id)
            if target and (people or without_people):
                deliveries.append(delivery(channel, _SHARED[channel]))  # the webhook is a secret: not copied here
            continue
        for person in people:
            address = _address(channel, person)
            if address:
                deliveries.append(delivery(channel, address, person))
    repository.add(db, deliveries)
    return list(in_app.values()), deliveries


def channel_enabled(channel: str) -> bool:
    return messaging.is_enabled(channel)


def channel_sends(channel: str) -> bool:
    """Whether messages on this channel leave the server: "log" only writes
    them to its log."""
    return any(name != "log" for name in messaging.configured(channel))


def slack_destination(db: Session, organisation_id: int) -> Optional[str]:
    """Where the organisation's Slack alerts go: its own webhook URL, read from
    its own row. None means it has none (or it can't be read), and then
    nothing is posted to Slack. Never a platform-wide fallback."""
    from modules.slack import service as slack
    from modules.slack.repository import get_organisation

    return slack.webhook_for(get_organisation(db, organisation_id))


def teams_destination(db: Session, organisation_id: int) -> Optional[str]:
    """The same for Teams: the organisation's own webhook, or None."""
    from modules.teams import service as teams
    from modules.teams.repository import get_organisation

    return teams.webhook_for(get_organisation(db, organisation_id))


def _shared_destination(db: Session, channel: str, organisation_id: int) -> Optional[str]:
    find = slack_destination if channel == "slack" else teams_destination
    return find(db, organisation_id)


def queue_direct(
    db: Session,
    *,
    organisation_id: int,
    channel: str,
    address: str,
    template: str,
    params: Optional[dict[str, Any]] = None,
    link: Optional[str] = None,
    locale: Optional[str] = None,
) -> NotificationDelivery:
    """A message to someone without an account (a customer), by address. The
    caller checks channel_enabled first. Does not flush or commit."""
    if not templates.exists(template):
        raise ValueError(f"unknown notification template {template!r}: add it to templates.py")
    row = NotificationDelivery(
        organisation_id=organisation_id, notification_id=None, recipient_id=None, channel=channel,
        address=address, template=template, params=params or None, link=link, status="pending",
        locale=templates.locale_or_default(locale, _default_locale()),
        attempts=0, next_attempt_at=_now(), created_at=_now(),
    )
    repository.add(db, [row])
    return row


def cancel(db: Session, delivery_id: int) -> bool:
    """Drops a delivery that hasn't been picked up for sending. No commit."""
    return repository.skip_pending(db, delivery_id)


# --- results ------------------------------------------------------------------------
# A module that queues messages can be told how each went, by template:
#   notifications.on_result("form.invitation", fn)   # fn(db, delivery), no commit
# It runs once the message is sent or has failed for good, and is saved with
# that result.

# modules whose import registers listeners
RESULT_MODULES = ["modules.customer_assignments.handlers"]
_listeners: dict[str, Callable[[Session, NotificationDelivery], None]] = {}


def on_result(template: str, fn: Callable[[Session, NotificationDelivery], None]) -> None:
    _listeners[template] = fn


def _tell(db: Session, row: NotificationDelivery) -> None:
    if row.status not in ("sent", "failed"):
        return
    for module in RESULT_MODULES:
        importlib.import_module(module)
    listener = _listeners.get(row.template)
    if listener is None:
        return
    try:
        # a listener that fails must not lose the send's own result
        with db.begin_nested():
            listener(db, row)
    except Exception:
        logger.exception("delivery {}: the {} listener failed", row.id, row.template)


# --- who sent a response ------------------------------------------------------------


def _response_id(row: Notification | NotificationDelivery) -> Optional[int]:
    """The response it is about. From its link, when it was made before the id was kept."""
    found = (row.params or {}).get("submission_id")
    if found is None and row.link:
        match = _RESPONSE_LINK.fullmatch(row.link)
        found = match.group(1) if match else None
    return int(found) if found is not None else None


def _templates(db: Session, rows: Sequence[Notification | NotificationDelivery], organisation_id: int) -> list[str]:
    """Each row's template as it may be read now. The name of who sent a
    response was put in the message when it came in: it is left out once the
    form is anonymous, or the response anonymised or gone. One query at most."""
    ids = {i for i in (_response_id(r) for r in rows if r.template == NAMES_SENDER) if i is not None}
    named = repository.responses_that_name_their_sender(
        db, organisation_id=organisation_id, submission_ids=sorted(ids),
    ) if ids else set()
    return [
        NAMES_NOBODY if r.template == NAMES_SENDER and _response_id(r) not in named else r.template for r in rows
    ]


# --- sending ------------------------------------------------------------------------


def _absolute(link: Optional[str]) -> Optional[str]:
    if link and link.startswith("/"):
        return Env.APP_URL + link
    return link


def message_for(row: NotificationDelivery) -> messaging.Message:
    session = object_session(row)
    [template] = _templates(session, [row], row.organisation_id) if session is not None else [row.template]
    text = templates.render(template, row.params, row.locale)
    # one line: a line break isn't allowed in an email's subject
    subject = " ".join(text.title.split())
    link = _absolute(row.link)
    address = row.address
    if row.channel in _SHARED:
        # looked up now, from the delivery's own organisation: a webhook
        # cleared since is not used, and one is never read from another row
        address = (
            _shared_destination(session, row.channel, row.organisation_id) if session is not None else None
        ) or ""
    common = dict(channel=row.channel, to=address, locale=row.locale, reference=f"delivery-{row.id}")
    if row.channel == "email":
        return messaging.Message(
            **common, subject=subject, text=templates.plain_text(text, link=link),
            html=templates.email_html(text, locale=row.locale, link=link, app_name=Env.APP_NAME),
        )
    if row.channel == "slack":
        return messaging.Message(**common, subject=subject, text="\n".join(p for p in (text.body, link) if p))
    if row.channel == "teams":
        # the link is the card's button, not part of the text
        return messaging.Message(**common, subject=subject, text=text.body, extra={"link": link})
    return messaging.Message(**common, text=templates.short_text(text, link=link))


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(60 * 2 ** max(0, attempts - 1), Env.NOTIFICATIONS_RETRY_BACKOFF_MAX_SECONDS))


def send_one(row: NotificationDelivery) -> None:
    """Sends a claimed delivery and records how it went. No commit."""
    now = _now()
    try:
        result = messaging.send(message_for(row))
    except Exception as exc:
        # Any error is this message's own failure: raised, it would stop the
        # ones behind it on every run. The text of one that isn't a provider's
        # answer can quote the message, so only its kind is kept
        known = isinstance(exc, messaging.MessagingError)
        reason = str(exc)[:_MAX_ERROR] if known else type(exc).__name__
        row.provider = exc.provider if known else None
        row.last_error = reason
        if (known and exc.permanent) or row.attempts >= Env.NOTIFICATIONS_MAX_ATTEMPTS:
            row.status = "failed"
            logger.warning("delivery {} ({}) failed for good: {}", row.id, row.channel, reason)
        else:
            row.status = "pending"
            row.next_attempt_at = now + _backoff(row.attempts)
        return
    row.status = "sent"
    row.sent_at = now
    row.provider = result.provider
    row.provider_message_id = result.message_id[:255] if result.message_id else None
    row.last_error = None


def deliver_due(db: Session, *, limit: Optional[int] = None) -> dict[str, int]:
    """One worker run: claims due deliveries (committed, so another worker
    skips them), sends each, and commits each result. When its time is up it
    gives back those it hasn't begun, for the next run."""
    started = time.monotonic()
    counts = {"sent": 0, "failed": 0, "retrying": 0}
    # an ended subscription sends nothing: its pending deliveries are skipped
    # first (in-app notifications still appear in the bell)
    if repository.skip_due_of_ended_subscriptions(db, today=subscription_policy.today()):
        db.commit()
    now, hold = _now(), timedelta(seconds=Env.NOTIFICATIONS_SENDING_TIMEOUT_SECONDS)
    rows = repository.claim_due(db, now=now, limit=limit or Env.NOTIFICATIONS_DELIVER_BATCH_SIZE, hold=hold)
    claimed = [(row.id, getattr(row, "was_due_at", None) or now) for row in rows]
    db.commit()
    for done, row in enumerate(rows):
        if time.monotonic() - started > Env.NOTIFICATIONS_DELIVER_MAX_SECONDS:
            repository.release(db, claimed[done:], held_until=now + hold)
            db.commit()
            break
        with organisation_scope(db, row.organisation_id):
            send_one(row)
            _tell(db, row)
            counts["retrying" if row.status == "pending" else row.status] += 1
            db.commit()
    return counts


# --- the bell -----------------------------------------------------------------------


def _read(row: Notification, template: str, locale: str) -> NotificationRead:
    text = templates.render(template, row.params, locale)
    return NotificationRead(
        id=row.id, template=template, title=text.title, body=text.body, link=row.link,
        created_at=row.created_at, read_at=row.read_at,
    )


def list_mine(
    db: Session, *, employee: EmployeePrincipal, before_id: Optional[int], limit: int, unread_only: bool,
    locale: Optional[str],
) -> NotificationPage:
    locale = templates.locale_or_default(locale, _default_locale())
    rows = repository.list_for(db, recipient_id=employee.id, before_id=before_id, limit=limit + 1,
                               unread_only=unread_only)
    more = len(rows) > limit
    rows = rows[:limit]
    return NotificationPage(
        items=[_read(r, t, locale) for r, t in zip(rows, _templates(db, rows, employee.organisation_id))],
        next_before_id=rows[-1].id if more and rows else None,
        unread=repository.unread_count(db, recipient_id=employee.id),
    )


def unread_count(db: Session, *, employee: EmployeePrincipal) -> int:
    return repository.unread_count(db, recipient_id=employee.id)


def mark_read(db: Session, *, employee: EmployeePrincipal, ids: Optional[Sequence[int]]) -> MarkedRead:
    """Marks the caller's own notifications read (all of them without ids).
    Other people's ids are ignored: nobody can touch another's bell."""
    marked = repository.mark_read(db, recipient_id=employee.id, at=_now(), ids=ids)
    db.commit()
    return MarkedRead(marked=marked, unread=repository.unread_count(db, recipient_id=employee.id))


def mark_unread(db: Session, *, employee: EmployeePrincipal, notification_id: int) -> MarkedRead:
    if not repository.mark_unread(db, recipient_id=employee.id, notification_id=notification_id):
        raise AppError(404, "notifications.not_found")
    db.commit()
    return MarkedRead(marked=1, unread=repository.unread_count(db, recipient_id=employee.id))


# --- settings and tests (organisation admins) -----------------------------------------


def _ensure_admin(employee: EmployeePrincipal) -> None:
    if not (employee.is_admin or employee.is_platform_admin):
        raise AppError(403, "auth.org_admin_only")


def channels(employee: EmployeePrincipal) -> ChannelsInfo:
    _ensure_admin(employee)
    available = messaging.available()
    return ChannelsInfo(channels=[
        ChannelInfo(channel="in_app", enabled=True, providers=[], available=[]),
        *(
            ChannelInfo(channel=c, enabled=messaging.is_enabled(c), providers=messaging.configured(c),
                        available=available.get(c, []))
            for c in DELIVERY_CHANNELS
        ),
    ])


def send_test(db: Session, *, employee: EmployeePrincipal, payload: TestRequest) -> TestResult:
    """Notifies the caller on each channel asked for and sends at once, so
    the screen can say whether the channel works."""
    _ensure_admin(employee)
    results: list[ChannelResult] = []
    for channel in payload.channels:
        if channel != "in_app" and not messaging.is_enabled(channel):
            results.append(ChannelResult(channel=channel, status="skipped",
                                         detail=f"No {channel} provider is configured ({channel.upper()}_PROVIDERS)"))
            continue
        notes, deliveries = notify(
            db, organisation_id=employee.organisation_id, recipient_ids=[employee.id], template="system.test",
            params={"app": Env.APP_NAME, "channel": channel}, link="/profile",
            channels=[channel], locale=payload.locale,
        )
        if channel == "in_app":
            results.append(ChannelResult(channel=channel, status="sent" if notes else "skipped",
                                         detail=None if notes else "Your account is not active"))
            continue
        if not deliveries:
            results.append(ChannelResult(channel=channel, status="skipped",
                                         detail="Your profile has no address for this channel"))
            continue
        row = deliveries[0]
        db.flush()
        row.status, row.attempts = "sending", 1
        send_one(row)
        results.append(ChannelResult(
            channel=channel, provider=row.provider, detail=row.last_error,
            status={"sent": "sent", "failed": "failed"}.get(row.status, "queued"),
        ))
    db.commit()
    return TestResult(results=results)


# --- retention --------------------------------------------------------------------


def purge(db: Session) -> dict[str, int]:
    now = _now()
    counts = repository.purge(
        db,
        read_before=now - timedelta(days=Env.NOTIFICATIONS_READ_RETENTION_DAYS),
        unread_before=now - timedelta(days=Env.NOTIFICATIONS_UNREAD_RETENTION_DAYS),
        deliveries_before=now - timedelta(days=Env.NOTIFICATIONS_DELIVERY_RETENTION_DAYS),
    )
    db.commit()
    return counts
