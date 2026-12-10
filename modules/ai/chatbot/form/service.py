from modules.ai.llm import generate_structured
from modules.forms.dto import FormCreate

from .dto import FormGenerateRequest, FormReviewRequest, FormReviewResponse
from .mapper import to_form_create
from .prompts import build_messages
from .review_prompts import build_review_messages
from .schema import GeneratedForm, ReviewResult


FEATURE = "form"  # env settings: AI_FORM_PROVIDERS, AI_FORM_MAX_TOKENS...


async def generate_form(request: FormGenerateRequest) -> FormCreate:
    """Build a complete form from a description. The result is the same
    payload the builder sends to POST /forms, already validated by FormCreate;
    a draft FormCreate rejects goes back to the model with the errors."""
    return await generate_structured(
        FEATURE,
        GeneratedForm,
        build_messages(request),
        lambda draft: to_form_create(draft, request),
    )


# ── AI review of question quality (E2.10, T2.10.14) ──────────────────────────

REVIEW_FEATURE = "form_review"  # env: AI_FORM_REVIEW_PROVIDERS..., else the AI_ defaults
MAX_ISSUES_PER_QUESTION = 3
_SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}


def keep_known(result: ReviewResult, request: FormReviewRequest) -> FormReviewResponse:
    """The issues about the questions sent, in their order, most severe first
    and at most three each; anything about a key that wasn't sent is dropped."""
    order = {q.key: i for i, q in enumerate(request.questions)}
    per_key: dict[str, int] = {}
    kept = []
    for issue in sorted(
        (i for i in result.issues if i.question_key in order),
        key=lambda i: (order[i.question_key], _SEVERITY_RANK[i.severity]),
    ):
        if per_key.get(issue.question_key, 0) >= MAX_ISSUES_PER_QUESTION:
            continue
        per_key[issue.question_key] = per_key.get(issue.question_key, 0) + 1
        kept.append(issue)
    return FormReviewResponse(issues=kept)


async def review_form(request: FormReviewRequest) -> FormReviewResponse:
    """Problems with the questions' wording and options. Nothing is changed:
    the author reads them and edits the questions."""
    return await generate_structured(
        REVIEW_FEATURE, ReviewResult, build_review_messages(request), lambda result: keep_known(result, request),
    )
