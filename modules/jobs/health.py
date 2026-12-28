"""Worker health (T3.7.6): how much waits in each queue and for how long, and
an alert when the deadline job stops running.

Everything here says how much and since when, over every organisation. It never
says whose it is, what is in it or why a job failed: not in the answers, the
email or the log.

The alert can't come from the worker, which may be what is down. The scheduler
tick looks (service.run_scheduled_jobs), and the email goes straight out:
queued, it would wait for a job of the same worker.
"""

import threading
from datetime import datetime, timedelta, timezone
from typing import Optional

from loguru import logger
from sqlalchemy.orm import Session

from common.services import messaging
from common.worker import heartbeat
from config import AuthEnv, EventsEnv, NotificationsEnv, RedisEnv
from config import WorkflowsEnv as Env
from db import system_session
from modules.employees import repository as employees_repository
from modules.events import repository as events_repository
from modules.notifications import repository as notifications_repository
from modules.notifications import templates
from modules.workflow_tasks import repository as tasks_repository
from modules.workflows import repository as workflows_repository

from . import repository
from .dto import PulseRead, QueueHealthRead, WorkerHealthRead

# an outage that lasts is told again after this, and one that nobody could be
# told of is tried again sooner
ALERT_AGAIN_SECONDS = 6 * 3600
ALERT_RETRY_SECONDS = 300
# the tick goes on after this, however slow the email provider is
SEND_MAX_SECONDS = 5
TEMPLATE = "system.worker_late"
PAGE = "/health"  # where platform admins see the numbers


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _alert_after() -> int:
    """A job that runs seldom is not late after one interval."""
    return max(Env.WORKFLOWS_DEADLINE_ALERT_SECONDS, 3 * Env.WORKFLOWS_DEADLINE_SECONDS)


def _runner() -> str:
    return "celery" if RedisEnv.JOBS_RUNNER == "celery" else "inline"


def _on_time(pulse: heartbeat.Pulse, now: datetime) -> bool:
    if Env.WORKFLOWS_DEADLINE_SECONDS <= 0:
        return True  # switched off
    if not pulse.reachable:
        # the worker gets its jobs from there; the inline runner doesn't need it
        return _runner() != "celery"
    return pulse.silent_for(now) <= _alert_after()


def _deadlines() -> PulseRead:
    found = heartbeat.pulse(heartbeat.DEADLINES)
    return PulseRead(ok=_on_time(found, _now()), deadlines_last_run_at=found.last)


def _the_rest_on_time(runs: heartbeat.Runs, now: datetime) -> bool:
    """The scheduler, the event relay and the messages. What can't be known is
    not on time; without any Redis that is so in production only, as a
    developer's machine may do without."""
    if not runs.set_up:
        return not AuthEnv.IS_PRODUCTION
    if not runs.reachable:
        return False
    return not runs.late(runs.scheduler, heartbeat.SCHEDULER_SECONDS, now) and not any(
        every > 0 and runs.late(runs.done.get(job), every, now)
        for job, every in (
            ("events.relay", EventsEnv.EVENTS_RELAY_SECONDS),
            ("notifications.deliver", NotificationsEnv.NOTIFICATIONS_DELIVER_SECONDS),
        )
    )


def pulse() -> PulseRead:
    """For an outside monitor: whether the jobs that people wait for are on
    time. Asks only Redis."""
    found = _deadlines()
    return PulseRead(
        ok=found.ok and _the_rest_on_time(heartbeat.runs(), _now()), deadlines_last_run_at=found.deadlines_last_run_at,
    )


def read(db: Session) -> WorkerHealthRead:
    """`db` is a platform admin's session, which sees every organisation. The
    queries are the jobs' own, counted."""
    now = _now()

    def queue(name: str, depth: int, oldest: Optional[datetime]) -> QueueHealthRead:
        lag = max(0, int((now - oldest).total_seconds())) if oldest is not None else None
        return QueueHealthRead(name=name, depth=depth, lag_seconds=lag)

    return WorkerHealthRead(
        **_deadlines().model_dump(),
        runner=_runner(),
        checked_at=now,
        deadlines_alert_after_seconds=_alert_after(),
        queues=[
            queue("events", *events_repository.pending_depth(db, now=now)),
            queue("workflow_steps", *workflows_repository.due_depth(db, now=now)),
            queue("deadlines", *tasks_repository.due_timers_depth(db, now=now)),
            queue("deliveries", *notifications_repository.due_depth(db, now=now)),
        ],
        failed_jobs_24h=repository.count_failed_since(db, now - timedelta(hours=24)),
    )


# --- the alert -------------------------------------------------------------------


def _message(email: str, locale: str, minutes: int) -> messaging.Message:
    text = templates.render(TEMPLATE, {"app": NotificationsEnv.APP_NAME, "minutes": minutes}, locale)
    link = NotificationsEnv.APP_URL + PAGE
    return messaging.Message(
        channel="email", to=email, locale=locale, subject=" ".join(text.title.split()),
        text=templates.plain_text(text, link=link),
        html=templates.email_html(text, locale=locale, link=link, app_name=NotificationsEnv.APP_NAME),
    )


def _send(messages: list[messaging.Message]) -> None:
    """In a thread of its own, as a provider's timeouts can add up to more than
    a tick has. Only the thread knows how it went: it asks for another try
    itself, once every email has failed. One that is merely slow is never sent
    again meanwhile."""
    def run() -> None:
        sent = 0
        for message in messages:
            try:
                messaging.send(message)
                sent += 1
            except Exception as exc:
                logger.warning("worker alert: an email could not be sent ({})", type(exc).__name__)
        if not sent:
            heartbeat.retry_alert(heartbeat.DEADLINES, seconds=ALERT_RETRY_SECONDS)

    thread = threading.Thread(target=run, name="worker-alert", daemon=True)
    thread.start()
    thread.join(SEND_MAX_SECONDS)


def _tell_platform_admins(minutes: int) -> None:
    if not messaging.is_enabled("email"):
        return
    default = templates.locale_or_default(NotificationsEnv.NOTIFICATIONS_DEFAULT_LOCALE, "en")
    with system_session() as db:  # they can be of any organisation
        people = employees_repository.active_platform_admins(db)
    messages = [
        _message(email, templates.locale_or_default(locale, default), minutes) for email, locale in people if email
    ]
    if messages:
        _send(messages)


def watch() -> None:
    """Every scheduler tick calls it: tells the platform admins, once per
    outage, that the deadline job is late. Never raises."""
    job = heartbeat.DEADLINES
    try:
        found, now = heartbeat.pulse(job), _now()
        if _on_time(found, now):
            if found.last is not None:
                heartbeat.clear_alert(job)
            return
        if not found.reachable:
            # each tick, and no email: who was told already is in Redis too
            logger.error("the worker's Redis can't be reached, so background jobs are not running")
            return
        if not heartbeat.claim_alert(job, seconds=ALERT_AGAIN_SECONDS):
            return
        minutes = int(found.silent_for(now) // 60)
        logger.error("the workflow deadline job has not finished for {} minutes: is the worker running?", minutes)
        try:
            _tell_platform_admins(minutes)
        except Exception as exc:
            logger.warning("worker alert: nobody could be told ({})", type(exc).__name__)
            heartbeat.retry_alert(job, seconds=ALERT_RETRY_SECONDS)
    except Exception as exc:
        logger.warning("worker alert: the check failed ({})", type(exc).__name__)
