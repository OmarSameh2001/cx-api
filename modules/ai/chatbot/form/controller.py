from modules.auth.dto import EmployeePrincipal
from modules.forms.dto import FormCreate

from . import service
from .dto import FormGenerateRequest, FormReviewRequest, FormReviewResponse


async def generate_form(*, payload: FormGenerateRequest, employee: EmployeePrincipal) -> FormCreate:
    # nothing is saved: the builder loads the draft and the user saves it
    return await service.generate_form(payload)


async def review_form(*, payload: FormReviewRequest, employee: EmployeePrincipal) -> FormReviewResponse:
    # read only: the questions come from the builder, nothing is saved
    return await service.review_form(payload)
