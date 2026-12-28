"""Form settings that live on the server, not on each form (E2.2)."""

import os
from datetime import datetime, timezone

from dotenv import load_dotenv

from config import AuthEnv

load_dotenv()


def _int(name: str, default: str) -> int:
    return int(os.getenv(name, default))


def _moment(name: str, default: str) -> datetime:
    at = datetime.fromisoformat((os.getenv(name) or default).strip())
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)


# Signs prefilled links, resume links, edit links and shuffle seeds. Changing
# it ends every link already handed out.
FORM_LINK_SECRET = os.getenv("FORM_LINK_SECRET", AuthEnv.JWT_SECRET + ":forms")

# Since when whoever sent a response reads why it was rejected (M3, B2). What a
# reviewer or an approver wrote before this moment was written for colleagues,
# so the sender is never shown it.
SENDER_READS_REASONS_FROM = _moment("SENDER_READS_REASONS_FROM", "2026-12-28T00:00:00+00:00")

# A public respondent's saved draft (save and continue later) expires this
# many days after it was last saved.
PUBLIC_DRAFT_TTL_DAYS = _int("PUBLIC_DRAFT_TTL_DAYS", "30")

# Public forms take no sign-in, so they are limited per IP address and per
# respondent (form + email, personal link or browser). Phones on one mobile
# network, and everyone on a shop's Wi-Fi, share an address.
PUBLIC_FORM_LOADS_PER_MINUTE_PER_IP = _int("PUBLIC_FORM_LOADS_PER_MINUTE_PER_IP", "120")
# picker searches (T2.10.10), counted apart from form loads
PUBLIC_LOOKUPS_PER_MINUTE_PER_IP = _int("PUBLIC_LOOKUPS_PER_MINUTE_PER_IP", "600")
PUBLIC_SUBMITS_PER_MINUTE_PER_IP = _int("PUBLIC_SUBMITS_PER_MINUTE_PER_IP", "30")
PUBLIC_SUBMITS_PER_HOUR_PER_RESPONDENT = _int("PUBLIC_SUBMITS_PER_HOUR_PER_RESPONDENT", "10")
PUBLIC_DRAFT_SAVES_PER_MINUTE_PER_IP = _int("PUBLIC_DRAFT_SAVES_PER_MINUTE_PER_IP", "30")

# CAPTCHA on public forms: turnstile, hcaptcha or recaptcha (v2). Unset, no
# form asks for one. The site key goes to the browser; the secret never does.
CAPTCHA_PROVIDER = os.getenv("CAPTCHA_PROVIDER", "").strip().lower()
CAPTCHA_SITE_KEY = os.getenv("CAPTCHA_SITE_KEY", "").strip()
CAPTCHA_SECRET_KEY = os.getenv("CAPTCHA_SECRET_KEY", "").strip()
CAPTCHA_TIMEOUT_SECONDS = _int("CAPTCHA_TIMEOUT_SECONDS", "5")

# dry runs of a form's logic (T2.10.26) per employee per minute: each one
# works out a path and a score, and may ask the written-answer grader
DRY_RUNS_PER_MINUTE = _int("FORM_DRY_RUNS_PER_MINUTE", "60")
