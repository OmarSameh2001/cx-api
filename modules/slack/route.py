from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from common.rate_limit import enforce
from config import ConnectorsEnv
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import SlackCheck, SlackSettings, SlackWebhookSet

# Organisation admin only (checked in the service): the organisation is always
# the caller's, from the token. The webhook is stored encrypted, never returned.
router = APIRouter(prefix="/slack", tags=["slack"])


@router.get("", response_model=SlackSettings)
def get_settings(db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    return controller.get_settings(db, employee)


@router.put("", response_model=SlackSettings)
def set_webhook(
    payload: SlackWebhookSet,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """Sets the organisation's Slack incoming-webhook URL (https://hooks.slack.com/services/...)."""
    return controller.set_webhook(db, payload, employee)


@router.delete("", response_model=SlackSettings)
def clear_webhook(db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    """Removes it: nothing is posted to Slack any more."""
    return controller.clear_webhook(db, employee)


@router.post("/test", response_model=SlackCheck)
def test_webhook(db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    """Posts a test message to the organisation's own webhook."""
    enforce(f"slack-test:{employee.id}", ConnectorsEnv.CONNECTORS_TESTS_PER_MINUTE, 60)
    return controller.test_webhook(db, employee)
