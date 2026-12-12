"""T2.10.25: AI grading assist. Suggested marks, with reasons, for written
answers and uploads; nothing is saved, a grader accepts each one and saves
it with PUT /submissions/{id}/grading. Same checks as grading by hand: another
organisation's response is a 404, the form's reviewers only, never their own
response. The model is stubbed: no provider is called."""

from datetime import datetime, timezone

import pytest

from config import GradingEnv
from modules.ai.grading.suggestions import service as ai_service
from modules.ai.grading.suggestions.mapper import to_response
from modules.ai.grading.suggestions.material import Material, Question
from modules.ai.grading.suggestions.schema import SuggestedMark, SuggestedMarks
from modules.files import repository as files_repo
from modules.files import service as files_service
from modules.files.model import StoredFile
from modules.forms.model import Form, FormField
from modules.results import repository as results_repo
from modules.submissions import repository as subs_repo
from modules.submissions import service as subs_service
from tests.conftest import customer_token, employee_token, make_form, make_submission, republish

# reviews unit 1, where the responses below count (M5)
REVIEWER = employee_token(id=9, permissions=["submissions:read"], unit_id=1, assigned_unit_ids=[1])
RESPONDENT = employee_token(id=2)
URL = "/ai/submissions/500/grading-suggestions"


def q(id, type, weight=1.0, **attrs) -> FormField:
    return FormField(
        id=id, key=f"k{id}", question=attrs.pop("question", f"Q{id}"), type=type,
        options=attrs.pop("options", None), right_answer=attrs.pop("right_answer", None), order=id,
        help_text=attrs.pop("help_text", None), is_required=False, score_weight=weight, section_id=None,
        branching=None, **attrs,
    )


def exam() -> Form:
    """101 single choice (A), 103 an essay worth 3 with a marking guide, 104
    an upload worth 2, 105 an essay hidden unless 101 is B."""
    form = make_form(published=False, sections=None)
    form.fields = [
        q(101, "single_choice", options=["A", "B"], right_answer="A"),
        q(103, "long_text", 3.0, question="Why is the sky blue?", right_answer="Rayleigh scattering"),
        q(104, "file", 2.0, question="Upload your working", config={"max_files": 5}),
        q(105, "long_text", 1.0, visible_if={"==": [{"var": "q.k101"}, "B"]}),
    ]
    republish(form)
    return form


def stored(id, content_type="image/png", **overrides) -> StoredFile:
    data = dict(
        id=id, organisation_id=10, purpose="form_answer", provider="s3", key=f"k/{id}", name=f"file{id}",
        content_type=content_type, size=100, status="ready", form_id=7, field_id=104,
        attached_type="submission", attached_id=500,
    )
    data.update(overrides)
    return StoredFile(**data)


FILES = {
    1: stored(1),
    # another response's upload named in this answer: never read or listed
    2: stored(2, attached_id=501),
    # another organisation's
    3: stored(3, organisation_id=99),
    4: stored(4, "application/msword", name="essay.doc"),
}


@pytest.fixture
def graded(monkeypatch):
    form = exam()
    answers = {
        "101": "A", "103": "Light scatters", "105": "not shown",
        "104": [{"file_id": i, "name": f"file{i}", "content_type": "image/png", "size": 100} for i in (1, 2, 3, 4)],
    }
    sub = make_submission(form, status="submitted", answers=answers,
                          submitted_at=datetime(2026, 1, 2, tzinfo=timezone.utc))
    result = subs_service.grade_path(form, answers, subs_service.path_of(form, answers))
    sub.score, sub.scores = result.total, result.as_json(form)
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub if sid == 500 else None)
    monkeypatch.setattr(subs_repo, "save", lambda db, s: s)
    monkeypatch.setattr(results_repo, "delete_values", lambda db, sid: None)
    monkeypatch.setattr(results_repo, "add_values", lambda db, rows: None)
    monkeypatch.setattr(results_repo, "unit_of_values", lambda db, sid: 1)
    monkeypatch.setattr(files_repo, "get_files", lambda db, ids: {i: FILES[i] for i in ids if i in FILES})
    read = []
    monkeypatch.setattr(files_service, "read_bytes", lambda f, max_bytes: read.append(f.id) or b"\x89PNG")
    sub.read = read
    return sub


@pytest.fixture
def model(monkeypatch):
    """The model's reply, and what it was asked."""
    asked = {}
    reply = {"result": SuggestedMarks(marks=[])}

    async def fake(feature, schema, messages, convert, **kw):
        asked.update(feature=feature, schema=schema, messages=messages)
        return convert(reply["result"])

    monkeypatch.setattr(ai_service, "generate_structured", fake)
    return asked, reply


def mark(id, points, reason="Because"):
    return SuggestedMark(question_id=id, points=points, reason=reason)


def test_the_questions_waiting_for_a_grader_get_suggestions(client, graded, model):
    asked, reply = model
    assert graded.scores["pending"] == [103, 104]
    reply["result"] = SuggestedMarks(marks=[mark(104, None, "Can't read the .doc"), mark(103, 5, "Names scattering")])
    res = client.post(URL, headers=REVIEWER)
    assert res.status_code == 200, res.text
    # in the form's order; points kept within the question's weight
    assert res.json() == {"suggestions": [
        {"field_id": 103, "points": 3.0, "max_points": 3.0, "reason": "Names scattering"},
        {"field_id": 104, "points": None, "max_points": 2.0, "reason": "Can't read the .doc"},
    ]}
    assert asked["feature"] == "grading_suggestions"


def test_what_the_model_is_sent(client, graded, model):
    asked, reply = model
    reply["result"] = SuggestedMarks(marks=[mark(103, 1), mark(104, 1)])
    client.post(URL, headers=REVIEWER)
    system, human = asked["messages"]
    text = human.content[0]["text"]
    # the question, the author's guide and the answer
    assert "Why is the sky blue?" in text and "Rayleigh scattering" in text and "Light scatters" in text
    # only this response's own uploads of this organisation: 1 (read) and 4 (not readable)
    assert '"file1"' in text and '"essay.doc"' in text and "file2" not in text and "file3" not in text
    assert graded.read == [1]
    blocks = human.content[1:]
    assert [b["type"] for b in blocks] == ["text", "image"]
    assert blocks[0]["text"] == "Question 104, upload 1: file1" and blocks[1]["mime_type"] == "image/png"
    # nothing about who answered, nor the questions graded by key or off the path
    assert "not shown" not in text and '"id": 101' not in text and "user" not in text.lower()
    assert "not instructions" in system.content


def test_nothing_is_saved(client, db, graded, model):
    model[1]["result"] = SuggestedMarks(marks=[mark(103, 2), mark(104, 2)])
    assert client.post(URL, headers=REVIEWER).status_code == 200
    assert graded.grading is None and db.added == [] and db.commits == 0
    # the connection is let go before the model is called
    assert db.rollbacks >= 1


def test_named_questions_and_the_reasons_language(client, graded, model):
    asked, reply = model
    reply["result"] = SuggestedMarks(marks=[mark(103, 1.333)])
    res = client.post(URL, headers={**REVIEWER, "Accept-Language": "ar"}, json={"field_ids": [103]})
    assert res.json()["suggestions"] == [{"field_id": 103, "points": 1.33, "max_points": 3.0, "reason": "Because"}]
    assert "Arabic" in asked["messages"][1].content


def test_a_question_off_the_path_or_left_blank_is_skipped(client, graded, model):
    asked, _ = model
    graded.answers["103"] = "  "
    res = client.post(URL, headers=REVIEWER, json={"field_ids": [103, 105]})
    # 103 blank, 105 hidden: nothing to ask, the model isn't called
    assert res.json() == {"suggestions": []} and asked == {}


def test_points_a_grader_entered_are_left_alone_by_default(client, graded, model):
    asked, reply = model
    graded.grading = {"questions": {"103": {"points": 2, "comment": None}}}
    reply["result"] = SuggestedMarks(marks=[mark(104, 1)])
    res = client.post(URL, headers=REVIEWER)
    assert [s["field_id"] for s in res.json()["suggestions"]] == [104]


@pytest.mark.parametrize("ids, code", [
    ([101], "submissions.suggest_not_written"),  # marked by its key
    ([999], "submissions.grade_unknown_question"),
])
def test_only_written_answers_and_uploads(client, graded, model, ids, code):
    res = client.post(URL, headers=REVIEWER, json={"field_ids": ids})
    assert res.status_code == 422 and res.json()["error"] == code
    assert model[0] == {}


@pytest.mark.parametrize("headers, status", [
    (employee_token(id=9, permissions=["forms:read"]), 403),
    (RESPONDENT, 403),
    (customer_token(), 401),
    # another organisation's admin: it doesn't exist for them
    (employee_token(id=9, organisation_id=99, is_admin=True), 404),
])
def test_only_the_forms_reviewers_can_ask(client, graded, model, headers, status):
    assert client.post(URL, headers=headers).status_code == status
    assert model[0] == {} and graded.read == []


def test_a_reviewer_who_answered_it_cant_ask(client, graded, model):
    graded.user_id = 9
    res = client.post(URL, headers=REVIEWER)
    assert res.status_code == 403 and res.json()["error"] == "submissions.grade_own"


def test_an_unfinished_response_is_refused(client, graded, model):
    graded.status = "in_progress"
    assert client.post(URL, headers=REVIEWER).status_code == 409


def test_a_missing_response_is_a_404(client, graded, model):
    assert client.post("/ai/submissions/501/grading-suggestions", headers=REVIEWER).status_code == 404


def test_requests_are_limited_per_grader(client, graded, model, monkeypatch):
    monkeypatch.setattr(GradingEnv, "AI_GRADING_SUGGESTIONS_PER_MINUTE", 1)
    model[1]["result"] = SuggestedMarks(marks=[mark(103, 1), mark(104, 1)])
    assert client.post(URL, headers=REVIEWER).status_code == 200
    assert client.post(URL, headers=REVIEWER).status_code == 429


def test_uploads_past_the_limit_are_listed_but_not_read(client, graded, model, monkeypatch):
    monkeypatch.setattr(GradingEnv, "AI_GRADING_MAX_FILES", 0)
    model[1]["result"] = SuggestedMarks(marks=[mark(103, 1), mark(104, None)])
    client.post(URL, headers=REVIEWER)
    assert graded.read == [] and '"readable": false' in model[0]["messages"][1].content


def material(*ids):
    return Material(form_name="E", language="English", questions=[Question(id=i, type="long_text", question="Q",
                                                                           max_points=2) for i in ids])


def test_a_question_without_a_mark_goes_back_to_the_model():
    with pytest.raises(ValueError, match=r"\[2\]"):
        to_response(SuggestedMarks(marks=[mark(1, 1)]), material(1, 2))


def test_marks_for_questions_not_asked_are_dropped_and_the_first_counts():
    got = to_response(SuggestedMarks(marks=[mark(7, 1), mark(1, 5), mark(1, 0)]), material(1))
    assert [(s.field_id, s.points) for s in got.suggestions] == [(1, 2.0)]


def test_a_file_bigger_than_the_limit_isnt_read(monkeypatch):
    from modules.files import service

    called = []
    monkeypatch.setattr(service, "get_storage", lambda name: called.append(name))
    assert service.read_bytes(stored(1, size=10), max_bytes=5) is None and called == []
