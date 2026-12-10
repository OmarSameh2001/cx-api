import json

from langchain_core.messages import HumanMessage, SystemMessage

from modules.ai.prompts.loader import PromptDir

from ..dto import FormReviewRequest


prompts = PromptDir(__file__)


def build_review_messages(request: FormReviewRequest) -> list:
    """The questions as JSON (only what a reviewer reads), and what to look for."""
    questions = [
        {k: v for k, v in q.model_dump().items() if v not in (None, [], "")}
        for q in request.questions
    ]
    return [
        SystemMessage(content=prompts.render("system")),
        HumanMessage(content=prompts.render(
            "user",
            form_type="exam" if request.type == "exam" else "questionnaire",
            language=request.language or "the language the questions are written in",
            questions=json.dumps(questions, ensure_ascii=False, indent=1),
        )),
    ]
