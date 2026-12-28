from fastapi import APIRouter, Depends

from common.decorator.permission import require_permission
from common.rate_limit import enforce
from config import AIEnv
from modules.ai.errors import AI_ERROR_RESPONSES
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee
from modules.forms.dto import FormCreate

from . import controller
from .dto import FormGenerateRequest, FormReviewRequest, FormReviewResponse


router = APIRouter(prefix="/forms")


@router.post("/generate", response_model=FormCreate, responses=AI_ERROR_RESPONSES)
# drafting a form is part of creating one, and each call costs model usage
@require_permission("forms:create")
async def generate_form(
    payload: FormGenerateRequest,
    employee: EmployeePrincipal = Depends(current_employee),
):
    """A complete form draft from a description, in the exact shape
    POST /forms accepts. Nothing is saved."""
    enforce(f"ai-form-generate:{employee.id}", AIEnv.AI_FORM_GENERATIONS_PER_MINUTE, 60)
    return await controller.generate_form(payload=payload, employee=employee)


@router.post("/review", response_model=FormReviewResponse, responses=AI_ERROR_RESPONSES)
# reviewing questions is part of writing a form, and each call costs model usage
@require_permission("forms:create")
async def review_form(
    payload: FormReviewRequest,
    employee: EmployeePrincipal = Depends(current_employee),
):
    """Problems with the wording and options of the questions sent (T2.10.14):
    leading, loaded, double-barrelled, duplicate... Nothing is changed or saved."""
    enforce(f"ai-form-review:{employee.id}", AIEnv.AI_FORM_REVIEWS_PER_MINUTE, 60)
    return await controller.review_form(payload=payload, employee=employee)
