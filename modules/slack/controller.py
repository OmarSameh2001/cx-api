from sqlalchemy.orm import Session

from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import SlackCheck, SlackSettings, SlackWebhookSet


def get_settings(db: Session, viewer: EmployeePrincipal) -> SlackSettings:
    return service.get_settings(db, viewer=viewer)


def set_webhook(db: Session, payload: SlackWebhookSet, viewer: EmployeePrincipal) -> SlackSettings:
    return service.set_webhook(db, viewer=viewer, url=payload.webhook_url)


def clear_webhook(db: Session, viewer: EmployeePrincipal) -> SlackSettings:
    return service.clear_webhook(db, viewer=viewer)


def test_webhook(db: Session, viewer: EmployeePrincipal) -> SlackCheck:
    return service.test_webhook(db, viewer=viewer)
