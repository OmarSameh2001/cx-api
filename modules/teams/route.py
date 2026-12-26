from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from common.rate_limit import enforce
from config import ConnectorsEnv
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import TeamsCheck, TeamsSettings, TeamsWebhookSet

# Organisation admin only (checked in the service): the organisation is always
# the caller's, from the token. The webhook is stored encrypted, never returned.
router = APIRouter(prefix="/teams", tags=["teams"])


@router.get("", response_model=TeamsSettings)
def get_settings(db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    return controller.get_settings(db, employee)


@router.put("", response_model=TeamsSettings)
def set_webhook(
    payload: TeamsWebhookSet,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """Sets the organisation's Teams webhook URL (from the Teams Workflows app)."""
    return controller.set_webhook(db, payload, employee)


@router.delete("", response_model=TeamsSettings)
def clear_webhook(db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    """Removes it: nothing is posted to Teams any more."""
    return controller.clear_webhook(db, employee)


@router.post("/test", response_model=TeamsCheck)
def test_webhook(db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    """Posts a test message to the organisation's own webhook."""
    enforce(f"teams-test:{employee.id}", ConnectorsEnv.CONNECTORS_TESTS_PER_MINUTE, 60)
    return controller.test_webhook(db, employee)
