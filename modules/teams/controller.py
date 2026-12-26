from sqlalchemy.orm import Session

from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import TeamsCheck, TeamsSettings, TeamsWebhookSet


def get_settings(db: Session, viewer: EmployeePrincipal) -> TeamsSettings:
    return service.get_settings(db, viewer=viewer)


def set_webhook(db: Session, payload: TeamsWebhookSet, viewer: EmployeePrincipal) -> TeamsSettings:
    return service.set_webhook(db, viewer=viewer, url=payload.webhook_url)


def clear_webhook(db: Session, viewer: EmployeePrincipal) -> TeamsSettings:
    return service.clear_webhook(db, viewer=viewer)


def test_webhook(db: Session, viewer: EmployeePrincipal) -> TeamsCheck:
    return service.test_webhook(db, viewer=viewer)
