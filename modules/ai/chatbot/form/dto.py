from typing import Literal, Optional

from pydantic import BaseModel, Field

from modules.forms.dto import MAX_OPTIONS, FieldKey, FormType, SubmitterType


class FormGenerateRequest(BaseModel):
    prompt: str = Field(min_length=3, max_length=4000)
    # left empty, the model picks from the prompt
    type: Optional[FormType] = None
    submitter_type: Optional[list[SubmitterType]] = Field(default=None, min_length=1)
    language: Optional[str] = Field(default=None, max_length=64)
    max_questions: int = Field(default=15, ge=1, le=50)


# ── AI review of question quality (E2.10, T2.10.14) ──────────────────────────

MAX_REVIEW_QUESTIONS = 100

IssueKind = Literal[
    "leading", "loaded", "double_barrelled", "duplicate", "ambiguous", "absolute",
    "negative", "reading_level", "options", "translation",
]
Severity = Literal["high", "medium", "low"]


class ReviewQuestion(BaseModel):
    key: FieldKey
    type: str = Field(max_length=32)
    question: str = Field(max_length=2000)
    # as many as a question may have; the builder cuts long texts to these limits
    options: Optional[list[str]] = Field(default=None, max_length=MAX_OPTIONS)
    help_text: Optional[str] = Field(default=None, max_length=1000)


class FormReviewRequest(BaseModel):
    """The questions the builder holds, saved or not. Only these are sent to
    the AI provider, never anybody's answers."""
    type: FormType = "questionnaire"
    # the language messages and suggestions come back in; empty: the questions'
    language: Optional[str] = Field(default=None, max_length=64)
    questions: list[ReviewQuestion] = Field(min_length=1, max_length=MAX_REVIEW_QUESTIONS)


class ReviewIssue(BaseModel):
    question_key: str = Field(description="The key of the question, exactly as given.")
    kind: IssueKind
    severity: Severity
    message: str = Field(max_length=500, description="What is wrong, in one sentence.")
    suggestion: Optional[str] = Field(
        default=None, max_length=1000, description="A better wording or better options.",
    )


class FormReviewResponse(BaseModel):
    issues: list[ReviewIssue]
