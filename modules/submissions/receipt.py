"""The email copy of a response's answers (T2.11.11), sent through the
notification service to a respondent who gave an address.

What goes in it: the answers the respondent gave on the path they took
(answers to questions their path skipped or a rule hid were already dropped
when the response was handed in), questions only, in the form's order, and
nothing else. Never an answer key, points or a score. Exams get none, and
neither do anonymous forms (nobody is named)."""

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from loguru import logger
from sqlalchemy.orm import Session

from modules.forms import behaviour
from modules.forms.dto import DISPLAY_TYPES
from modules.notifications import repository as notifications_repository
from modules.notifications import service as notifications

TEMPLATE = "form.receipt"
# addresses can be typed by anyone: a person gets a few copies an hour per
# form, however many times they (or someone else) send answers
MAX_PER_ADDRESS_PER_HOUR = 3
MAX_ANSWER_LENGTH = 500
MAX_TOTAL_LENGTH = 8000
# answers the email leaves out: files are not sent by mail
_SKIPPED_TYPES = DISPLAY_TYPES | {"file"}


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (list, tuple)):
        return ", ".join(_text(v) for v in value if v not in (None, ""))
    if isinstance(value, dict):
        return "; ".join(f"{k}: {_text(v)}" for k, v in value.items() if v not in (None, "", []))
    return "" if value is None else str(value).strip()


def lines(form, answers: Optional[dict[str, Any]]) -> list[str]:
    """One "question: answer" line per answered question, in the form's order."""
    out: list[str] = []
    for f in sorted(form.fields, key=lambda f: (f.order, f.id)):
        if f.type in _SKIPPED_TYPES:
            continue
        text = _text((answers or {}).get(str(f.id)))
        if not text:
            continue
        question = " ".join((f.question or "").split())
        out.append(f"{question}: {text[:MAX_ANSWER_LENGTH]}")
    return out


def wanted(form) -> bool:
    return (
        behaviour.settings_of(form).email_receipt
        and form.type == "questionnaire"
        and not behaviour.is_anonymous(form)
    )


def queue(
    db: Session, *, live, answered, answers: Optional[dict[str, Any]], email: Optional[str],
    name: Optional[str], locale: Optional[str] = None, submission_id: Optional[int] = None,
) -> bool:
    """Queues the receipt (not committed with a failure raised: a receipt
    never fails a response). `live` is the form as it is now (its settings
    decide), `answered` the version the respondent answered. Retention finds
    the receipt of a response by `submission_id`. True when queued."""
    try:
        email = (email or "").strip()
        if not email or not wanted(live) or not notifications.channel_enabled("email"):
            return False
        body = lines(answered, answers)
        if not body:
            return False
        since = datetime.now(timezone.utc) - timedelta(hours=1)
        if notifications_repository.count_recent_to(
            db, organisation_id=live.organisation_id, template=TEMPLATE, address=email, since=since,
        ) >= MAX_PER_ADDRESS_PER_HOUR:
            return False
        language = behaviour.settings_of(live).language
        of_response = {"submission_id": submission_id} if submission_id is not None else {}
        organisation = live.organisations.name if live.organisations is not None else ""
        notifications.queue_direct(
            db, organisation_id=live.organisation_id, channel="email", address=email, template=TEMPLATE,
            params={
                "form": " ".join((live.name or "").split()), "organisation": " ".join(organisation.split()),
                "name": " ".join((name or "").split()), "answers": "\n".join(body)[:MAX_TOTAL_LENGTH],
                **of_response,
            },
            locale=language if language != "auto" else locale,
        )
        return True
    except Exception:  # a receipt must never fail the response
        logger.exception("receipt for form {} not queued", getattr(live, "id", None))
        return False
