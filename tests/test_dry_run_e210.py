"""T2.10.26: a dry run of a form's logic. Answers in; the path, the questions
shown, the score and the ending out, as a submit works them out; what a
submit would refuse is listed; nothing is saved, emitted or logged. Only
those who may see the answer key may run it, and another organisation's
form is a 404."""

import json
from pathlib import Path as FsPath

import pytest

from common import rate_limit
from modules.audit import service as audit
from modules.events import service as events
from modules.forms import logic
from modules.forms import repository as forms_repo
from modules.forms import service as forms_service
from modules.forms.dto import DISPLAY_TYPES
from modules.forms.model import Form, FormField
from modules.submissions import service as subs_service
from tests.conftest import employee_token, make_form, republish

CASES = json.loads((FsPath(logic.__file__).parent / "logic_cases.json").read_text(encoding="utf-8"))
EDITOR = employee_token(id=1, permissions=["forms:read"])          # the creator
READER = employee_token(id=2, permissions=["forms:read"])          # may open it, not its key
REVIEWER = employee_token(id=3, permissions=["forms:read", "submissions:read"])
OTHER_ORG = employee_token(id=1, organisation_id=99, permissions=["forms:read", "forms:update"])
NOBODY = employee_token(id=1, permissions=[])


@pytest.fixture
def served(monkeypatch):
    """The form the repository returns, by id."""
    box = {}
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: box.get("form") if box.get("form") and fid == box["form"].id else None)
    return box


@pytest.fixture(autouse=True)
def nothing_written(monkeypatch):
    monkeypatch.setattr(events, "emit", lambda *a, **k: pytest.fail("a dry run emits nothing"))
    monkeypatch.setattr(audit, "record", lambda *a, **k: pytest.fail("a dry run logs nothing"))


def run(client, form_id=7, headers=EDITOR, **body):
    return client.post(f"/forms/{form_id}/dry-run", headers=headers, json=body)


def case_form(case: dict) -> Form:
    form = Form(
        id=7, name=case["name"], type="questionnaire", is_active=True, is_archived=False,
        submitter_type=["customer"], organisation_id=10, created_by=1,
        sections=case["form"].get("sections"), settings={},
    )
    form.fields = []
    for f in case["form"]["fields"]:
        ftype = f.get("type", "single_choice")
        form.fields.append(FormField(
            id=f["id"], key=f.get("key", f"k{f['id']}"), question=f"Q{f['id']}", type=ftype,
            options=f.get("options") or (["Yes", "No", "A", "B", "C"] if ftype in ("single_choice", "dropdown", "multi_choice") else None),
            order=f.get("order", 0), section_id=f.get("section_id"), visible_if=f.get("visible_if"),
            branching=f.get("branching"), config=f.get("config"), is_required=False, score_weight=0,
        ))
    return form


# ── the same path as the shared cases, and as a submit ──────────────────────────

@pytest.mark.parametrize("case", CASES["paths"], ids=lambda c: c["name"])
def test_every_shared_case_takes_the_same_path(client, served, case):
    form = served["form"] = case_form(case)
    res = run(client, version="draft", answers=case["answers"], hidden=case.get("hidden") or {},
              respondent={k: v for k, v in (case.get("respondent") or {}).items() if type(v) is int})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["sections"] == case["sections"]
    display = {f.id for f in form.fields if f.type in DISPLAY_TYPES}
    assert sorted(q["field_id"] for q in body["shown"]) == sorted(i for i in case["shown"] if i not in display)
    # what it keeps is what a submit keeps
    path = subs_service.path_of(form, case["answers"], case.get("hidden"), case.get("respondent"))
    assert body["answers"] == json.loads(json.dumps(subs_service._prune_to_path(form, case["answers"], path)))


# ── score, ending and problems ─────────────────────────────────────────────────

def test_an_exam_scores_as_a_submit_would(client, served):
    form = served["form"] = make_form(settings={"endings": [
        {"id": 1, "title": "Well done", "min_score": 50},
        {"id": 2, "title": "Try again"},
    ]})
    republish(form)
    answers = {"101": "A", "102": "Because of physics"}
    body = run(client, answers=answers).json()
    view = forms_service.published(form)
    expected = subs_service.grade_path(view, answers, subs_service.path_of(view, answers))
    assert body["version"] == form.current_version.number
    assert body["score"]["total"] == pytest.approx(expected.total)
    assert body["score"]["questions"][0]["field_id"] == 101
    assert body["ending"]["title"] == ("Well done" if expected.total >= 50 else "Try again")
    assert body["problems"] == []


def test_a_wrong_answer_earns_the_other_ending(client, served):
    form = served["form"] = make_form(settings={"endings": [
        {"id": 1, "title": "Well done", "min_score": 99},
        {"id": 2, "title": "Try again"},
    ]})
    republish(form)
    body = run(client, answers={"k101": "B"}).json()
    assert body["score"]["questions"][0]["score"] == 0
    assert body["ending"]["title"] == "Try again"


def test_what_a_submit_would_refuse_is_listed_not_raised(client, served):
    served["form"] = make_form()
    body = run(client, answers={"k101": "Z", "nope": 1}).json()
    assert [(p["key"], p["code"]) for p in body["problems"]] == [("k101", "submissions.answer_invalid")]
    assert body["unknown"] == ["nope"]
    # the refused answer counts for nothing, and the path is still given
    assert body["score"]["questions"][0]["score"] == 0
    assert body["sections"] == [1, 2]


def test_a_required_question_left_out_is_a_problem(client, served):
    served["form"] = make_form()
    body = run(client, answers={}).json()
    assert [(p["field_id"], p["code"]) for p in body["problems"]] == [(101, "submissions.field_required")]
    assert "Pick A" in body["problems"][0]["detail"]


def test_problems_come_in_the_callers_language(client, served):
    served["form"] = make_form()
    res = client.post("/forms/7/dry-run", headers={**EDITOR, "Accept-Language": "ar"}, json={"answers": {}})
    assert res.json()["problems"][0]["detail"] != res.json()["problems"][0]["code"]
    assert any("؀" <= ch <= "ۿ" for ch in res.json()["problems"][0]["detail"])


def test_answers_may_name_questions_by_key(client, served):
    served["form"] = make_form()
    body = run(client, answers={"k101": "A"}).json()
    assert body["answers"] == {"101": "A"}


# ── draft and published ─────────────────────────────────────────────────────────

def test_the_draft_or_the_published_version(client, served):
    form = served["form"] = make_form()
    form.fields[0].options = ["A", "B", "C"]
    form.fields[0].right_answer = "C"  # in the draft only
    published = run(client, answers={"101": "C"}).json()
    draft = run(client, version="draft", answers={"101": "C"}).json()
    assert published["version"] == 1 and any(p["field_id"] == 101 for p in published["problems"])
    assert draft["version"] is None and draft["problems"] == []
    assert draft["score"]["questions"][0]["score"] == 1


def test_an_unpublished_form_has_only_its_draft(client, served):
    served["form"] = make_form(published=False)
    res = run(client, answers={})
    assert res.status_code == 409 and res.json()["error"] == "forms.dry_run_unpublished"
    assert run(client, version="draft", answers={}).status_code == 200


# ── nothing saved ───────────────────────────────────────────────────────────────

def test_nothing_is_saved(client, served, db, monkeypatch):
    served["form"] = make_form()
    monkeypatch.setattr(subs_service.repository, "save", lambda *a, **k: pytest.fail("nothing is saved"))
    assert run(client, answers={"101": "A"}).status_code == 200
    assert (db.added, db.deleted, db.commits) == ([], [], 0)


# ── who may ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("headers, status", [
    (EDITOR, 200),
    (REVIEWER, 200),
    (READER, 403),      # could read its score and so its key
    (NOBODY, 403),
    (OTHER_ORG, 404),   # another organisation's form doesn't exist for them
])
def test_only_those_who_may_see_the_key(client, served, headers, status):
    served["form"] = make_form()
    res = run(client, headers=headers, answers={"101": "A"})
    assert res.status_code == status, res.text
    if status == 403 and headers is READER:
        assert res.json()["error"] == "forms.dry_run_denied"


def test_a_missing_form_is_a_404(client, served):
    assert run(client, form_id=8, answers={}).status_code == 404


def test_dry_runs_are_limited_per_employee(client, served, monkeypatch):
    from modules.forms import route

    served["form"] = make_form()
    keys = []

    def enforce(key, limit, window):
        keys.append(key)
        raise rate_limit._too_many(30)

    monkeypatch.setattr(route, "enforce", enforce)
    assert run(client, answers={}).status_code == 429
    assert keys == ["form-dry-run:1"]
