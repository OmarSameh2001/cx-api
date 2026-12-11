"""What the model is asked to return: a mark per question it was given."""

from typing import Optional

from pydantic import BaseModel, Field


class SuggestedMark(BaseModel):
    question_id: int = Field(description="The question's id, exactly as given.")
    points: Optional[float] = Field(
        default=None, ge=0,
        description=(
            "Points the answer earns, from 0 to the question's max_points. "
            "null only when the answer can't be judged, such as an upload you can't read."
        ),
    )
    reason: str = Field(
        max_length=600,
        description="Why, in one to three sentences a grader can check against the answer.",
    )


class SuggestedMarks(BaseModel):
    marks: list[SuggestedMark] = Field(default_factory=list)
