from fastapi import APIRouter

from .chatbot.form.route import router as form_router
from .grading.suggestions.route import router as grading_suggestions_router


# Every AI feature mounts here, under /ai. A new feature adds one line.
router = APIRouter(prefix="/ai", tags=["ai"])
router.include_router(form_router)
router.include_router(grading_suggestions_router)
