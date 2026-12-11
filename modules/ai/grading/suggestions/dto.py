from typing import Optional

from pydantic import BaseModel, Field

from config import GradingEnv


class GradingSuggestionsRequest(BaseModel):
    """The questions to suggest marks for. Left out: those waiting for a
    grader. Written answers and uploads only; a question off the
    respondent's path or left blank is skipped."""
    field_ids: Optional[list[int]] = Field(
        default=None, min_length=1, max_length=GradingEnv.AI_GRADING_MAX_QUESTIONS,
    )


class GradingSuggestion(BaseModel):
    field_id: int
    # None: the AI couldn't judge it (an upload it can't read)
    points: Optional[float]
    max_points: float
    reason: str


class GradingSuggestionsResponse(BaseModel):
    """Suggestions only: nothing is saved. A grader accepts each one into
    their marks and saves them with PUT /submissions/{id}/grading."""
    suggestions: list[GradingSuggestion]
