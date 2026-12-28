"""An organisation's own Microsoft Teams webhook (T3.6.7).

The admin pastes the URL that the Teams Workflows app gives ("Post to a channel
when a webhook request is received"). It holds a secret signature, so it is
stored encrypted, sealed to the organisation, and never returned, only a masked
hint. notifications.service.teams_destination reads it back for that
organisation alone: there is no shared webhook to fall back on, which would
show one organisation's alerts to all the others. Posting goes through
common.services.safe_http (no private addresses, no redirects).

Admin only (organisation admin or platform admin); the organisation is always
the caller's, from the token. Setting and clearing are audited; the URL is not.
"""

from typing import Optional

from sqlalchemy.orm import Session

from common.errors import AppError
from common.services import secrets
from common.services.messaging.base import MessagingError
from common.services.messaging.chat import is_teams_webhook, post_card
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.notifications.service import channel_sends
from modules.organisations.model import Organisation

from . import repository
from .dto import TeamsCheck, TeamsSettings


def _context(organisation_id: int) -> str:
    return f"teams:{organisation_id}"


def _ensure_admin(viewer: EmployeePrincipal) -> None:
    if not (viewer.is_admin or viewer.is_platform_admin):
        raise AppError(403, "teams.admin_only")


def _own(db: Session, viewer: EmployeePrincipal) -> Organisation:
    org = repository.get_organisation(db, viewer.organisation_id)
    if org is None:
        raise AppError(404, "organisations.not_found")
    return org


def _read(org: Organisation) -> TeamsSettings:
    on = channel_sends("teams")
    if not org.teams_webhook_encrypted:
        return TeamsSettings(configured=False, channel_on=on)
    return TeamsSettings(configured=True, webhook_masked=secrets.mask(org.teams_webhook_hint), channel_on=on)


def get_settings(db: Session, *, viewer: EmployeePrincipal) -> TeamsSettings:
    _ensure_admin(viewer)
    return _read(_own(db, viewer))


def set_webhook(db: Session, *, viewer: EmployeePrincipal, url: str) -> TeamsSettings:
    _ensure_admin(viewer)
    url = url.strip()
    if not is_teams_webhook(url):
        raise AppError(422, "teams.invalid_webhook")
    org = _own(db, viewer)
    try:
        org.teams_webhook_encrypted = secrets.encrypt(url, context=_context(org.id))
    except secrets.SecretsUnavailable:
        raise AppError(503, "teams.unavailable")
    org.teams_webhook_hint = secrets.hint(url)
    audit.record(db, "organisation.teams_changed", entity=org, data={"title": org.name, "state": "set"})
    db.commit()
    return _read(org)


def clear_webhook(db: Session, *, viewer: EmployeePrincipal) -> TeamsSettings:
    _ensure_admin(viewer)
    org = _own(db, viewer)
    if org.teams_webhook_encrypted:
        org.teams_webhook_encrypted = None
        org.teams_webhook_hint = None
        audit.record(db, "organisation.teams_changed", entity=org, data={"title": org.name, "state": "cleared"})
        db.commit()
    return _read(org)


def webhook_for(org: Optional[Organisation]) -> Optional[str]:
    """The decrypted webhook of this organisation, or None (none set, the key
    is gone or the token belongs to another organisation)."""
    if org is None or not org.teams_webhook_encrypted:
        return None
    try:
        url = secrets.decrypt(org.teams_webhook_encrypted, context=_context(org.id))
    except (secrets.SecretsUnavailable, secrets.SecretsInvalid):
        return None
    return url if is_teams_webhook(url) else None


def test_webhook(db: Session, *, viewer: EmployeePrincipal) -> TeamsCheck:
    """Posts a short message to the organisation's own webhook. A refusal is an
    answer (ok false and why), not an error of this call."""
    _ensure_admin(viewer)
    org = _own(db, viewer)
    if not org.teams_webhook_encrypted:
        raise AppError(404, "teams.not_configured")
    url = webhook_for(org)
    if url is None:
        raise AppError(409, "teams.unreadable")
    try:
        post_card(url, "Test message from CX: Teams alerts are connected.")
    except MessagingError as exc:
        return TeamsCheck(ok=False, error="rejected" if exc.permanent else "unreachable")
    return TeamsCheck(ok=True)
