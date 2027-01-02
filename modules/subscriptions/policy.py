"""What an ended subscription means (pure rules, no database).

An organisation's `subscription_end` is its last day, inclusive, in UTC;
None means it never ends. From the next UTC day the organisation is
read-only: its staff still sign in, read and export, but every write is
refused with 403 `organisations.subscription_expired`. Platform admins are
never blocked. modules/auth/route.current_principal applies this to every
authenticated request, with the date the session check already reads."""

from datetime import date, datetime, timezone
from typing import Optional

from common.errors import AppError

from .dto import SubscriptionStatus

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# Prefixes that stay open to an expired organisation's staff: signing in and
# out, refreshing, SSO, password reset, the user's own preferences.
OPEN_PREFIXES = ("/auth/", "/passwords/")

# POSTs that only read (a request body too big for a query string), so an
# expired organisation can still look at and export its data.
READ_ONLY_POSTS = frozenset({
    "/results/export", "/results/overview", "/results/query", "/results/summary", "/dashboards/query", "/dashboards/records",
})
# Dry runs and logic checks of a form change nothing.
READ_ONLY_POST_SUFFIXES = ("/dry-run",)
# A person's own bell: marking notifications read is not the organisation's data.
READ_MARKER_POSTS = frozenset({"/notifications/read-all"})


def today() -> date:
    return datetime.now(timezone.utc).date()


def is_expired(end: Optional[date], *, on: Optional[date] = None) -> bool:
    """Expired once today (UTC) is past the end date. None never expires."""
    return end is not None and (on or today()) > end


def status_of(end: Optional[date], *, on: Optional[date] = None) -> SubscriptionStatus:
    on = on or today()
    return SubscriptionStatus(
        end=end, expired=is_expired(end, on=on), days_left=None if end is None else (end - on).days,
    )


def is_read_only_request(method: str, path: str) -> bool:
    """True when the request can't change anything, so an expired
    organisation may still make it."""
    path = path.rstrip("/") or "/"
    if method.upper() not in WRITE_METHODS:
        return True
    if path.startswith(OPEN_PREFIXES):
        return True
    if method.upper() == "POST":
        if path in READ_ONLY_POSTS or path.endswith(READ_ONLY_POST_SUFFIXES) or path in READ_MARKER_POSTS:
            return True
        # /notifications/{id}/read and /unread
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "notifications" and parts[1].isdigit() and parts[2] in ("read", "unread"):
            return True
        # /workflows/{id}/check and /simulate: what a draft still needs or would do, change nothing
        if len(parts) == 3 and parts[0] == "workflows" and parts[1].isdigit() and parts[2] in ("check", "simulate"):
            return True
    return False


def ensure_writable(end: Optional[date], *, method: str, path: str, is_platform_admin: bool) -> None:
    """Raises 403 `organisations.subscription_expired` for a write by staff of
    an expired organisation."""
    if is_platform_admin or not is_expired(end):
        return
    if is_read_only_request(method, path):
        return
    raise AppError(403, "organisations.subscription_expired", ended_on=end.isoformat())
