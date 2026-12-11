from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from common import i18n
from common.rate_limit import enforce
from config import GradingEnv
from db import get_db
from modules.ai.errors import AI_ERROR_RESPONSES
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import GradingSuggestionsRequest, GradingSuggestionsResponse


router = APIRouter(prefix="/submissions")


@router.post(
    "/{submission_id}/grading-suggestions", response_model=GradingSuggestionsResponse, responses=AI_ERROR_RESPONSES,
)
# like grading by hand, the form's reviewers only (its creator, or
# submissions:read): checked in the service, so no permission decorator
async def suggest_grading(
    submission_id: int,
    request: Request,
    payload: GradingSuggestionsRequest = GradingSuggestionsRequest(),
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """Suggested points with a reason for written answers and uploads
    (T2.10.25). Nothing is saved: a grader accepts each one and saves their
    marks with PUT /submissions/{id}/grading."""
    enforce(f"ai-grading:{employee.id}", GradingEnv.AI_GRADING_SUGGESTIONS_PER_MINUTE, 60)
    return await controller.suggest(db, submission_id, payload, employee, i18n.request_locale(request))
