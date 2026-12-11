"""T2.10.23: branching in exams. An exam may show and hide questions and
route between sections, as questionnaires do (E2.3's "questionnaires only"
reversed). The server walks the path on submit, keeps only the answers on
it and scores only the questions on it; a late (timed-out) submit does the
same; a regrade follows the same path; and a shuffled attempt keeps a rule's
questions in their places, inside their sections."""

from datetime import datetime, timedelta, timezone

import pytest

from modules.forms import behaviour
from modules.forms.model import FormField
from modules.results import repository as results_repo
from modules.submissions import repository as subs_repo
from modules.submissions import service as subs_service
from tests.conftest import employee_token, make_form, make_submission, republish

TAKER = employee_token(id=2)


def branched_exam(**overrides):
    """Section 1: 101 (A is right) and, only when 101 is B, 103 (Y is
    right). Answering A ends the exam; B goes on to section 2 (102, a text
    answer the stub grades at half marks)."""
    form = make_form(published=False, max_attempts=None, **overrides)
    form.fields.append(FormField(
        id=103, key="k103", question="Why B?", type="single_choice", options=["X", "Y"],
        right_answer="Y", order=2, help_text=None, is_required=False, score_weight=1.0,
        section_id=1, branching=None, visible_if={"==": [{"var": "q.k101"}, "B"]},
    ))
    form.sections[0]["routes"] = [{"when": {"==": [{"var": "q.k101"}, "A"]}, "to": "end"}]
    republish(form)
    return form


@pytest.fixture
def attempt(monkeypatch):
    box = {}

    def start(answers, **kw):
        form = branched_exam()
        sub = make_submission(form, answers=answers, **kw)
        box["sub"] = sub
        monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub)
        monkeypatch.setattr(subs_repo, "lock_submission", lambda db, sid: None)
        monkeypatch.setattr(subs_repo, "save", lambda db, s: s)
        monkeypatch.setattr(results_repo, "add_values", lambda db, rows: box.setdefault("values", []).extend(rows))
        return sub

    return start


def submit(client, answers=None):
    return client.post("/submissions/500/submit", headers=TAKER, json={"answers": answers or {}})


def test_an_exam_with_rules_and_routes_is_saved(client, monkeypatch):
    from modules.forms import repository as forms_repo

    saved = {}

    def create_form(db, *, data, fields, **k):
        saved.update(data=data, fields=fields)
        raise RuntimeError("saved")

    monkeypatch.setattr(forms_repo, "create_form", create_form)
    with pytest.raises(RuntimeError):
        client.post("/forms", headers=employee_token(id=1, permissions=["forms:create"]), json={
            "name": "Branched exam", "type": "exam", "submitter_type": ["employee"], "time_limit_minutes": 10,
            "sections": [
                {"id": 1, "title": "One", "order": 0, "routes": [{"when": {"==": [{"var": "q.a"}, "A"]}, "to": "end"}]},
                {"id": 2, "title": "Two", "order": 1},
            ],
            "fields": [
                {"key": "a", "question": "A or B?", "type": "single_choice", "options": ["A", "B"], "right_answer": "A",
                 "score_weight": 1, "section_id": 1, "order": 0},
                {"key": "why", "question": "Why?", "type": "single_choice", "options": ["X", "Y"], "right_answer": "Y",
                 "score_weight": 1, "section_id": 1, "order": 1, "visible_if": {"==": [{"var": "q.a"}, "B"]}},
                {"key": "more", "question": "More", "type": "text", "right_answer": "x", "score_weight": 1,
                 "section_id": 2, "order": 2},
            ],
        })
    assert saved["data"]["sections"][0]["routes"][0]["to"] == "end"
    assert saved["fields"][1]["visible_if"] == {"==": [{"var": "q.a"}, "B"]}


def test_the_short_path_is_scored_on_its_own_questions(client, attempt):
    sub = attempt({"101": "A", "102": "never asked", "103": "Y"})
    res = submit(client)
    assert res.status_code == 200, res.text
    # only 101 was on the path, and it's right: 100, not dragged down by section 2
    assert sub.answers == {"101": "A"}
    assert sub.score == pytest.approx(100)
    assert [q["field_id"] for q in sub.scores["questions"]] == [101]


def test_the_long_path_counts_the_follow_up_and_the_second_section(client, attempt):
    sub = attempt({"101": "B", "103": "Y", "102": "physics"})
    assert submit(client).status_code == 200
    assert sub.answers == {"101": "B", "103": "Y", "102": "physics"}
    # section 1 (weight 1): 101 wrong, 103 right = 50; section 2 (weight 3): text at half = 50
    assert sub.score == pytest.approx(50)
    assert sorted(q["field_id"] for q in sub.scores["questions"]) == [101, 102, 103]


def test_a_timed_out_attempt_is_scored_on_the_path_it_reached(client, attempt):
    now = datetime.now(timezone.utc)
    sub = attempt({"101": "A", "103": "Y"}, expires_at=now - timedelta(seconds=5))
    res = submit(client)  # the browser's auto-submit when time runs out, inside the grace
    assert res.status_code == 200, res.text
    assert sub.status == "late"
    assert sub.answers == {"101": "A"} and sub.score == pytest.approx(100)


def test_a_regrade_follows_the_same_path(client, attempt):
    sub = attempt({"101": "B", "103": "Y", "102": "physics"})
    assert submit(client).status_code == 200
    before = sub.score
    form = subs_service.as_answered(sub)
    path = subs_service.path_of(form, sub.answers, sub.hidden_fields)
    assert subs_service.grade_path(form, sub.answers, path).total == pytest.approx(before)


def test_rules_and_routes_reach_the_exam_taker(client, attempt):
    attempt({})
    body = client.get("/submissions/500/form", headers=TAKER).json()
    assert body["sections"][0]["routes"] == [{"when": {"==": [{"var": "q.k101"}, "A"]}, "to": "end"}]
    follow_up = next(f for f in body["fields"] if f["id"] == 103)
    assert follow_up["visible_if"] == {"==": [{"var": "q.k101"}, "B"]}
    # and never the answer key
    assert all(f.get("right_answer") is None for f in body["fields"])


# ── shuffling ───────────────────────────────────────────────────────────────────

def shuffle_form():
    """Section 1: q1 decides q3 (by rule); q2, q4, q5 are free. Section 2: q6-q8."""
    form = make_form(published=False, settings={"shuffle_questions": True})
    def q(i, section, **kw):
        return FormField(id=i, key=f"q{i}", question=f"Q{i}", type="single_choice", options=["A", "B"],
                         right_answer="A", order=i, help_text=None, is_required=False, score_weight=1.0,
                         section_id=section, branching=None, **kw)
    form.fields = [q(1, 1), q(2, 1), q(3, 1, visible_if={"==": [{"var": "q.q1"}, "B"]}), q(4, 1), q(5, 1),
                   q(6, 2), q(7, 2), q(8, 2)]
    return form


def test_a_shuffle_keeps_a_rules_questions_in_their_places():
    form = shuffle_form()
    moved = False
    for seed in range(40):
        ids = behaviour.shuffled_order(form, seed)["fields"]
        # q1 reads before q3, both where the form put them
        assert ids[0] == 1 and ids[2] == 3
        # the others shuffle, inside their own section
        assert sorted(ids[:5]) == [1, 2, 3, 4, 5] and sorted(ids[5:]) == [6, 7, 8]
        moved = moved or ids != [1, 2, 3, 4, 5, 6, 7, 8]
    assert moved, "the free questions never moved"


def test_without_rules_every_question_shuffles_in_its_section():
    form = shuffle_form()
    form.fields[2].visible_if = None
    firsts = {behaviour.shuffled_order(form, seed)["fields"][0] for seed in range(60)}
    assert firsts == {1, 2, 3, 4, 5}


def test_section_weights_add_up_without_leftovers():
    """Thirds of 50, 100 and 0 left 49.99999999999999; one division gives 50."""
    from types import SimpleNamespace as NS

    from modules.submissions.service import grade

    fields = [
        NS(id=i, key=f"q{i}", type="single_choice", options=["a", "b"], right_answer="a",
           score_weight=1, section_id=s, scoring=None, config={})
        for i, s in ((1, 1), (2, 1), (3, 2), (4, 3))
    ]
    form = NS(type="exam", organisation_id=1, scoring=None, fields=fields,
              sections=[{"id": 1}, {"id": 2}, {"id": 3}])
    got = grade(form, {"1": "a", "2": "b", "3": "a", "4": "b"})
    assert got.total == 50
