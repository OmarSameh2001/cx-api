"""The wait node (T4.1.3): on at a set time, or once something happened to the
response.

`wake_at` is worked out when the instance comes to the node and stays until it
leaves, so a step that is tried again waits for the same moment. The engine's
queue takes the instance up when that has come.

An event is read off the response, not awaited: one graded before the instance
came here goes on at once, and what wakes it (handlers.py) only makes it look
again. It looks with the response locked, so nothing happens in between.
"""

from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from modules.submissions import service as submissions_service

from .steps import Go, Result, Step, StepFailed, Wait


def _now() -> datetime:
    return datetime.now(timezone.utc)


def has_happened(event: str, submission: Any) -> bool:
    if event == "submission.graded":
        return submissions_service._score_is_final(submission)
    return submission.review_status in ("approved", "rejected")


def _moment(step: Step, value: Any) -> datetime:
    """The date or time a rule gave: a date begins at midnight, and a time says
    its offset or is the organisation's."""
    try:
        at = (
            datetime.combine(date.fromisoformat(value), time()) if len(value) == 10 else datetime.fromisoformat(value)
        )
        if at.tzinfo is None:
            at = at.replace(tzinfo=ZoneInfo(step.calendar.timezone))
        return at.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        raise StepFailed("wait_date_invalid") from None


def _until(step: Step) -> Optional[datetime]:
    config = step.node.config
    if config.duration is not None:
        return _now() + timedelta(**{config.duration.unit: config.duration.amount})
    return _moment(step, step.value(config.until)) if config.until is not None else None


def wait(step: Step) -> Result:
    config, instance = step.node.config, step.instance
    if config.event is not None and has_happened(config.event, step.submission):
        instance.wake_at = None
        return Go()
    if instance.wake_at is None:
        # not logged: the date can be an answer
        instance.wake_at = _until(step)
    if instance.wake_at is None or instance.wake_at > _now():
        return Wait()
    instance.wake_at = None
    return Go("timeout" if config.event is not None else "next")
