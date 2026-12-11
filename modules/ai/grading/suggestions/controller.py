from sqlalchemy.orm import Session

from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import GradingSuggestionsRequest, GradingSuggestionsResponse


async def suggest(
    db: Session, submission_id: int, payload: GradingSuggestionsRequest, employee: EmployeePrincipal, locale: str,
) -> GradingSuggestionsResponse:
    # read only: the grader accepts what they agree with and saves it themselves
    return await service.suggest(db, submission_id, payload, employee, locale)
