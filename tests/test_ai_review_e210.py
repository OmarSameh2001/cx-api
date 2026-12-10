"""E2.10, T2.10.14: AI review of question quality. The model is stubbed
here; the evaluation set in tests/fixtures/question_review_cases.json runs
against a real provider only with AI_LIVE_EVAL=1."""

import asyncio
import json
import os
from pathlib import Path

import pytest

from modules.ai.chatbot.form import service as ai_service
from modules.ai.chatbot.form.dto import FormReviewRequest, ReviewIssue
from modules.ai.chatbot.form.review_prompts import build_review_messages
from modules.ai.chatbot.form.schema import ReviewResult
from modules.ai.llm import chain
from tests.conftest import employee_token

CASES = json.loads((Path(__file__).parent / "fixtures" / "question_review_cases.json").read_text(encoding="utf-8"))
WRITER = employee_token(id=1, permissions=["forms:create"])
AGENT = employee_token(id=2, permissions=["forms:read"])

QUESTIONS = [
    {"key": "q1", "type": "scale", "question": "How amazing was our friendly staff?", "options": ["Poor", "Great"]},
    {"key": "q2", "type": "boolean", "question": "Was it clean and quick?"},
]


def issue(key, kind="leading", severity="medium"):
    return ReviewIssue(question_key=key, kind=kind, severity=severity, message="m", suggestion="s")


@pytest.fixture
def model(monkeypatch):
    """The model's reply, and what it was asked."""
    asked = {}
    reply = {"result": ReviewResult(issues=[])}

    async def fake(feature, schema, messages, convert, **kw):
        asked.update(feature=feature, schema=schema, messages=messages)
        return convert(reply["result"])

    monkeypatch.setattr(ai_service, "generate_structured", fake)
    return asked, reply


def test_an_agent_without_forms_create_cant_ask(client, model):
    res = client.post("/ai/forms/review", headers=AGENT, json={"questions": QUESTIONS})
    assert res.status_code == 403
    assert model[0] == {}


def test_the_review_lists_issues_per_question_most_severe_first(client, model):
    asked, reply = model
    reply["result"] = ReviewResult(issues=[
        issue("q2", "double_barrelled", "high"),
        issue("q1", "leading", "low"),
        issue("q1", "loaded", "high"),
        issue("invented", "ambiguous", "high"),
    ])
    res = client.post("/ai/forms/review", headers=WRITER, json={"questions": QUESTIONS, "language": "English"})
    assert res.status_code == 200, res.text
    got = [(i["question_key"], i["kind"]) for i in res.json()["issues"]]
    # in the form's order, most severe first; a key that wasn't sent is dropped
    assert got == [("q1", "loaded"), ("q1", "leading"), ("q2", "double_barrelled")]
    assert asked["feature"] == "form_review"


def test_at_most_three_issues_per_question(model):
    request = FormReviewRequest(questions=QUESTIONS)
    result = ReviewResult(issues=[issue("q1", k) for k in ("leading", "loaded", "ambiguous", "absolute")])
    assert len(ai_service.keep_known(result, request).issues) == 3


def test_only_the_questions_are_sent():
    messages = build_review_messages(FormReviewRequest(type="exam", language="Arabic", questions=QUESTIONS))
    text = messages[1].content
    assert '"key": "q1"' in text and "How amazing" in text and "Arabic" in text and "exam" in text
    assert "answers" not in text.lower()
    # the system prompt names every kind the API accepts
    for kind in ReviewIssue.model_fields["kind"].annotation.__args__:
        assert f'"{kind}"' in messages[0].content


def test_requests_are_bounded(client, model):
    assert client.post("/ai/forms/review", headers=WRITER, json={"questions": []}).status_code == 422
    many = [{"key": f"q{i}", "type": "text", "question": "Q"} for i in range(101)]
    assert client.post("/ai/forms/review", headers=WRITER, json={"questions": many}).status_code == 422
    long = [{"key": "q1", "type": "text", "question": "x" * 2001}]
    assert client.post("/ai/forms/review", headers=WRITER, json={"questions": long}).status_code == 422


def test_the_evaluation_set_is_well_formed():
    kinds = set(ReviewIssue.model_fields["kind"].annotation.__args__)
    assert len(CASES["cases"]) >= 10
    for case in CASES["cases"]:
        FormReviewRequest(questions=[case["question"]], language=case["language"])
        assert set(case["expect"]) <= kinds, case["name"]
    languages = {c["language"] for c in CASES["cases"]}
    assert languages == {"English", "Arabic"}


@pytest.mark.skipif(os.getenv("AI_LIVE_EVAL") != "1", reason="calls the AI provider; set AI_LIVE_EVAL=1")
@pytest.mark.parametrize("case", CASES["cases"], ids=[c["name"] for c in CASES["cases"]])
def test_live_review_matches_the_evaluation_set(case):
    # asyncio.run makes a new event loop per case, and a cached chain's
    # clients stay bound to the loop that made them ("Event loop is closed"),
    # which then marks the providers down for the cases after it
    chain.get_chain.cache_clear()
    chain._down_until.clear()
    request = FormReviewRequest(questions=[case["question"]], language=case["language"])
    found = {i.kind for i in asyncio.run(ai_service.review_form(request)).issues}
    if case["expect"]:
        assert found & set(case["expect"]), f"{case['name']}: got {found}"
    else:
        assert not found, f"{case['name']}: flagged {found}"
