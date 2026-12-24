"""E2.4: scoring. The "scored" switch (T2.4.1), points per answer with
reverse scoring (T2.4.2), section scores and the weighted total (T2.4.3),
grade bands and pass/fail (T2.4.4), rules for skipped and hidden questions
(T2.4.5), grading by hand (T2.4.6) and regrading with a fixed answer key
(T2.4.7)."""

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from modules.audit.model import AuditEvent
from modules.events.model import OutboxEvent
from modules.forms import repository as forms_repo
from modules.forms import service as forms_service
from modules.forms.dto import FormScoring, stored_scoring, validate_question_scoring
from modules.forms.model import Form, FormField, FormVersion
from modules.results import repository as results_repo
from modules.submissions import repository as subs_repo
from modules.submissions import service as subs_service
from tests.conftest import employee_token, customer_token, make_form, make_submission, republish

CREATOR = employee_token(id=1, permissions=["forms:create"])
# reviews unit 1, where the responses below count (M5)
REVIEWER = employee_token(id=9, permissions=["submissions:read"], unit_id=1, assigned_unit_ids=[1])
RESPONDENT = employee_token(id=2)


def q(id, type, weight=1.0, section_id=None, **attrs) -> FormField:
    return FormField(
        id=id, key=f"k{id}", question=f"Q{id}", type=type, options=attrs.pop("options", None),
        right_answer=attrs.pop("right_answer", None), order=id, help_text=None,
        is_required=False, score_weight=weight, section_id=section_id, branching=None, **attrs,
    )


def scored(fields, sections=None, form_type="questionnaire", **scoring) -> Form:
    """A published questionnaire with its "scored" switch on (an exam is always scored)."""
    form = make_form(published=False, type=form_type, sections=sections,
                     scoring={"enabled": True, **scoring} if form_type == "questionnaire" else scoring or None)
    form.fields = fields
    republish(form)
    return form


def grade(form, answers, **kw):
    return subs_service.grade(form, answers, **kw)


def earned(result, field_id):
    return result.questions[field_id][0]


# ── T2.4.1 the "scored" switch ────────────────────────────────────────────────

def test_a_questionnaire_is_scored_only_with_its_switch_on():
    off = make_form(type="questionnaire")
    result = grade(off, {"101": "A"})
    assert not result.scored and result.total == 0.0 and result.questions == {}
    assert result.as_json(off) == {"total": 0.0, "sections": [], "questions": [], "scored": False}

    on = make_form(type="questionnaire", scoring={"enabled": True})
    assert grade(on, {"101": "A"}).scored
    # an exam needs no switch
    assert grade(make_form(), {"101": "A"}).scored


def test_the_scoring_config_is_frozen_into_the_version():
    form = make_form(type="questionnaire", published=False, scoring={"enabled": True, "pass_mark": 50})
    version = republish(form)
    assert version.snapshot["scoring"] == {"enabled": True, "pass_mark": 50}
    form.scoring = None  # the draft changes; what respondents answered doesn't
    published = forms_service.published(form)
    assert published.scoring == {"enabled": True, "pass_mark": 50}
    assert subs_service.is_scored(published) and not subs_service.is_scored(form)


def test_an_unscored_response_sends_no_graded_event(client, db, monkeypatch):
    from modules.customers import repository as customers_repo

    form = make_form(type="questionnaire")
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda db, t: form)
    monkeypatch.setattr(subs_repo, "count_finalized_attempts", lambda db, **kw: 0)
    monkeypatch.setattr(customers_repo, "get_by_email", lambda db, **kw: None)
    res = client.post("/public/forms/tok/submit", json={
        "customer": {"email": "ann@acme.io", "first_name": "Ann", "last_name": "Lee"}, "answers": {"101": "A"},
    })
    assert res.status_code == 201, res.text
    assert [o.event_type for o in db.added if isinstance(o, OutboxEvent)] == ["submission.submitted"]


# ── T2.4.2 points per answer ──────────────────────────────────────────────────

def test_points_questions_earn_their_answers_value_by_default():
    form = scored([
        q(1, "scale"),  # 1-5
        q(2, "scale", config={"min": 0, "max": 10}),
        q(3, "rating", config={"levels": 4}),
        q(4, "nps", weight=2.0),
    ])
    result = grade(form, {"1": 4, "2": 5, "3": 4, "4": 7})
    assert earned(result, 1) == pytest.approx(4 / 5)
    assert earned(result, 2) == pytest.approx(0.5)
    assert earned(result, 3) == pytest.approx(1.0)
    assert earned(result, 4) == pytest.approx(2 * 0.7)


def test_custom_points_and_reverse_scoring():
    form = scored([
        q(1, "scale", scoring={"points": [0, 0, 1, 2, 4]}),
        q(2, "scale", scoring={"points": [0, 0, 1, 2, 4], "reverse": True}),
        # set for another number of answers: the defaults apply
        q(3, "scale", scoring={"points": [1, 2, 3]}),
    ])
    result = grade(form, {"1": 4, "2": 2, "3": 5})
    assert earned(result, 1) == pytest.approx(0.5)
    assert earned(result, 2) == pytest.approx(0.5)  # 2 reversed is 4
    assert earned(result, 3) == pytest.approx(1.0)


def test_likert_rows_are_averaged_and_can_be_reversed():
    config = {"rows": ["Helpful", "Rude"]}
    form = scored([q(1, "likert", config=config, scoring={"reverse_rows": ["Rude"]})])
    result = grade(form, {"1": {"Helpful": "Agree", "Rude": "Strongly disagree"}})
    assert earned(result, 1) == pytest.approx((4 / 5 + 5 / 5) / 2)


def test_a_blank_likert_row_follows_the_unanswered_rule():
    config = {"rows": ["A", "B"]}
    answers = {"1": {"A": "Strongly agree"}}
    assert earned(grade(scored([q(1, "likert", config=config)]), answers), 1) == pytest.approx(0.5)
    excluded = scored([q(1, "likert", config=config)], unanswered="exclude")
    assert earned(grade(excluded, answers), 1) == pytest.approx(1.0)


# ── T2.4.5 skipped, hidden and not applicable ────────────────────────────────

def test_not_applicable_is_left_out_unless_it_counts_as_zero():
    fields = [q(1, "scale", config={"allow_na": True}), q(2, "scale")]
    answers = {"1": "na", "2": 5}
    assert grade(scored(fields), answers).total == pytest.approx(100.0)
    assert grade(scored(fields, not_applicable="zero"), answers).total == pytest.approx(50.0)


def test_a_blank_answer_counts_zero_unless_excluded():
    fields = [q(1, "boolean", right_answer="true"), q(2, "boolean", right_answer="true")]
    assert grade(scored(fields), {"1": True}).total == pytest.approx(50.0)
    assert grade(scored(fields, unanswered="exclude"), {"1": True}).total == pytest.approx(100.0)


def test_a_hidden_question_is_left_out_unless_it_counts_as_zero():
    fields = [q(1, "boolean", right_answer="true"), q(2, "boolean", right_answer="true")]
    assert grade(scored(fields), {"1": True}, shown={1}).total == pytest.approx(100.0)
    result = grade(scored(fields, hidden="zero"), {"1": True}, shown={1})
    assert result.total == pytest.approx(50.0) and result.questions[2] == (0.0, 1.0)


def test_a_skipped_section_counts_zero_when_hidden_counts_as_zero():
    sections = [{"id": 1, "title": "A", "order": 0, "score_weight": 1.0},
                {"id": 2, "title": "B", "order": 1, "score_weight": 1.0}]
    fields = [q(1, "boolean", right_answer="true", section_id=1), q(2, "boolean", right_answer="true", section_id=2)]
    assert grade(scored(fields, sections), {"1": True}, visited={1}).total == pytest.approx(100.0)
    result = grade(scored(fields, sections, hidden="zero"), {"1": True}, visited={1})
    assert result.total == pytest.approx(50.0)
    assert [s["id"] for s in result.sections] == [1, 2]


# ── T2.4.3 / T2.4.4 sections, bands, pass/fail ───────────────────────────────

SECTIONS = [{"id": 1, "title": "A", "order": 0, "score_weight": 1.0},
            {"id": 2, "title": "B", "order": 1, "score_weight": 3.0}]


def two_sections(**scoring):
    return scored([
        q(1, "boolean", right_answer="true", section_id=1),
        q(2, "boolean", right_answer="true", section_id=2),
        q(3, "boolean", right_answer="true", section_id=2),
    ], SECTIONS, **scoring)


def test_sections_are_weighted_and_broken_down():
    result = grade(two_sections(), {"1": True, "2": True, "3": False})
    assert result.total == pytest.approx(0.25 * 100 + 0.75 * 50)
    assert result.sections == [{"id": 1, "score": 100.0, "weight": 1.0}, {"id": 2, "score": 50.0, "weight": 3.0}]


def test_bands_and_pass_marks():
    form = two_sections(
        pass_mark=60, bands=[{"label": "Gold", "min_score": 90}, {"label": "Silver", "min_score": 60}],
        section_pass_marks=[{"section_id": 2, "min_score": 60}], decimals=1,
    )
    result = grade(form, {"1": True, "2": True, "3": False})
    # 62.5 passes the total's mark, but section 2 (50) misses its own
    assert (result.total, result.band, result.passed) == (62.5, "Silver", False)
    assert result.sections[1]["passed"] is False and "passed" not in result.sections[0]
    full = grade(form, {"1": True, "2": True, "3": True})
    assert (full.band, full.passed) == ("Gold", True)
    low = grade(form, {})
    assert (low.band, low.passed) == (None, False)


def test_no_pass_mark_means_no_verdict():
    assert grade(two_sections(), {"1": True}).passed is None


def test_scores_are_rounded_to_the_configured_decimals():
    form = scored([q(i, "boolean", right_answer="true") for i in (1, 2, 3)], decimals=2)
    assert grade(form, {"1": True}).total == 33.33


def test_scoring_bands_must_differ_and_are_sorted():
    config = FormScoring(bands=[{"label": "B", "min_score": 50}, {"label": "A", "min_score": 80}])
    assert [b.label for b in config.bands] == ["B", "A"]
    with pytest.raises(ValidationError):
        FormScoring(bands=[{"label": "A", "min_score": 50}, {"label": "B", "min_score": 50}])
    with pytest.raises(ValidationError):
        FormScoring(bands=[{"label": "A", "min_score": 50}, {"label": "a", "min_score": 60}])


def test_stored_scoring_drops_defaults_and_marks_of_missing_sections():
    assert stored_scoring(FormScoring(), None) is None
    config = FormScoring(enabled=True, section_pass_marks=[{"section_id": 1, "min_score": 50},
                                                           {"section_id": 9, "min_score": 50}])
    assert stored_scoring(config, [{"id": 1}]) == {"enabled": True,
                                                   "section_pass_marks": [{"section_id": 1, "min_score": 50.0}]}


@pytest.mark.parametrize("field_type, config, scoring", [
    ("single_choice", None, {"reverse": True}),
    ("scale", None, {"points": [1, 2, 3]}),
    ("scale", None, {"points": [0, 0, 0, 0, 0]}),
    ("rating", None, {"reverse_rows": ["A"]}),
    ("likert", {"rows": ["A"]}, {"reverse_rows": ["B"]}),
])
def test_question_scoring_is_checked_against_its_question(field_type, config, scoring):
    with pytest.raises(ValueError):
        validate_question_scoring(field_type, config, scoring)


def test_question_scoring_drops_its_defaults():
    assert validate_question_scoring("scale", None, {"reverse": False}) is None
    assert validate_question_scoring("nps", None, {"reverse": True}) == {"reverse": True}


# ── saving and publishing scoring ─────────────────────────────────────────────

@pytest.fixture
def created(monkeypatch):
    saved = {}

    def create_form(db, *, data, fields, created_by, before_commit=None):
        form = Form(**data, created_by=created_by)
        form.id, form.is_active, form.is_archived = 70, False, False
        form.created_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        form.fields = [FormField(id=900 + i, **{k: v for k, v in f.items() if k != "id"})
                       for i, f in enumerate(fields)]
        saved["form"] = form
        return form

    monkeypatch.setattr(forms_repo, "create_form", create_form)
    monkeypatch.setattr(forms_repo, "form_has_submissions", lambda db, fid: False)
    return saved


def post(client, fields, scoring=None):
    body = {"name": "Survey", "type": "questionnaire", "submitter_type": ["customer"], "is_active": False,
            "fields": fields}
    if scoring is not None:
        body["scoring"] = scoring
    return client.post("/forms", headers=CREATOR, json=body)


def test_a_form_saves_its_scoring_and_points(client, created):
    res = post(client, [{"question": "How likely?", "type": "nps", "score_weight": 2,
                         "scoring": {"reverse": True}}],
               scoring={"enabled": True, "pass_mark": 70, "bands": [{"label": "Good", "min_score": 70}]})
    assert res.status_code == 201, res.text
    form = created["form"]
    assert form.scoring == {"enabled": True, "pass_mark": 70.0, "bands": [{"label": "Good", "min_score": 70.0}]}
    assert form.fields[0].scoring == {"reverse": True}
    body = res.json()
    assert body["scoring"]["enabled"] is True and body["scoring"]["unanswered"] == "zero"
    assert body["fields"][0]["scoring"] == {"reverse": True}


@pytest.mark.parametrize("field", [
    {"question": "Pick", "type": "single_choice", "options": ["A", "B"], "scoring": {"reverse": True}},
    {"question": "Rate", "type": "rating", "scoring": {"points": [1, 2]}},
    {"question": "Rate", "type": "rating", "score_weight": -1},
])
def test_bad_question_scoring_is_refused(client, created, field):
    assert post(client, [field]).status_code == 422
    assert "form" not in created


def test_a_publish_that_changes_scoring_is_logged_as_an_answer_key_change(db):
    form = make_form(type="questionnaire", scoring={"enabled": True})
    old = form.current_version.snapshot
    form.scoring = {"enabled": True, "pass_mark": 80}
    form.fields[0].scoring = None
    changes, _ = forms_service._answer_key_changes(old, forms_service.snapshot_of(form))
    assert changes == {"scoring": [{"enabled": True}, {"enabled": True, "pass_mark": 80}]}
    assert forms_service._scoring_changed(old, forms_service.snapshot_of(form))


def test_a_version_from_before_scoring_compares_equal_to_none():
    form = make_form()
    snapshot = forms_service.snapshot_of(form)
    legacy = {**snapshot, "fields": [{k: v for k, v in f.items() if k != "scoring"} for f in snapshot["fields"]]}
    legacy.pop("scoring")
    assert forms_service._comparable(legacy) == forms_service._comparable(snapshot)
    assert forms_service._answer_key_changes(legacy, snapshot) == ({}, {})


def test_readers_who_cant_see_answers_dont_see_points(client, monkeypatch):
    form = make_form()
    form.fields[0].scoring = {"reverse": True}
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form)
    monkeypatch.setattr(forms_repo, "form_has_submissions", lambda db, fid: False)
    reader = client.get("/forms/7", headers=employee_token(id=9, permissions=["forms:read"])).json()
    assert {f["scoring"] for f in reader["fields"]} == {None}
    creator = client.get("/forms/7", headers=CREATOR).json()
    assert creator["fields"][0]["scoring"] == {"reverse": True}


# ── T2.4.6 grading by hand ────────────────────────────────────────────────────

def essay_exam() -> Form:
    """An exam: 101 single choice (worth 1, right answer A) and 103, an essay worth 3."""
    form = make_form(published=False, sections=None)
    form.fields = [form.fields[0], q(103, "long_text", weight=3.0)]
    form.fields[0].section_id = None
    form.scoring = {"pass_mark": 50, "bands": [{"label": "Pass", "min_score": 50}]}
    republish(form)
    return form


@pytest.fixture
def graded(monkeypatch):
    """A submitted essay exam (submission 500, by employee 2) behind the repository stubs."""
    form = essay_exam()
    answers = {"101": "A", "103": "An essay"}
    sub = make_submission(form, status="submitted", answers=answers,
                          submitted_at=datetime(2026, 1, 2, tzinfo=timezone.utc))
    result = subs_service.grade(form, answers)
    sub.score, sub.scores = result.total, result.as_json(form)
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub if sid == 500 else None)
    monkeypatch.setattr(subs_repo, "save", lambda db, s: s)
    monkeypatch.setattr(results_repo, "delete_values", lambda db, sid: None)
    monkeypatch.setattr(results_repo, "add_values", lambda db, rows: None)
    monkeypatch.setattr(results_repo, "unit_of_values", lambda db, sid: 1)
    return sub


def audits(db, action):
    return [o for o in db.added if isinstance(o, AuditEvent) and o.action == action]


def test_an_essay_awaits_a_grader_and_is_left_out_until_then(graded):
    assert graded.score == pytest.approx(100.0)  # only the choice counts so far
    assert graded.scores["pending"] == [103]
    assert graded.scores["band"] is None and graded.scores["passed"] is None


def test_a_reviewer_grades_an_essay(client, db, graded):
    res = client.put("/submissions/500/grading", headers=REVIEWER, json={
        "questions": {"103": {"points": 1.5, "comment": "Good start, thin on examples"}},
    })
    assert res.status_code == 200, res.text
    assert graded.score == pytest.approx(2.5 / 4 * 100)
    assert graded.scores["pending"] == [] and graded.scores["manual"] == [103]
    assert (graded.scores["band"], graded.scores["passed"]) == ("Pass", True)
    entry = graded.grading["questions"]["103"]
    assert (entry["points"], entry["by"]) == (1.5, 9)
    [log] = audits(db, "submission.graded")
    assert log.changes == {"score": [100.0, 62.5]} and log.data["questions"] == [103]
    # the score is final now: graded goes out once
    assert [o.event_type for o in db.added if isinstance(o, OutboxEvent)] == ["submission.graded"]
    assert res.json()["grading"]["questions"]["103"]["comment"] == "Good start, thin on examples"


def test_an_override_replaces_the_total_and_keeps_its_reason_internal(client, db, graded):
    res = client.put("/submissions/500/grading", headers=REVIEWER, json={
        "questions": {"103": {"points": 0, "comment": "Off topic"}},
        "override": {"score": 55, "reason": "Appeal upheld by the panel"},
    })
    assert res.status_code == 200, res.text
    assert graded.score == 55 and graded.scores["computed"] == pytest.approx(25.0)
    assert graded.scores["overridden"] is True and graded.scores["passed"] is True
    [log] = audits(db, "submission.score_overridden")
    assert log.changes == {"override": [None, 55.0]} and log.data["reason"] == "Appeal upheld by the panel"
    assert res.json()["grading"]["override"]["reason"] == "Appeal upheld by the panel"
    assert res.json()["can_grade"] is True

    # the respondent, once results are revealed: comments yes, the reason no
    graded.results_revealed = True
    mine = client.get("/submissions/500/detail", headers=RESPONDENT).json()
    assert mine["score"] == 55
    assert mine["grading"] == {"questions": {"103": {"points": 0.0, "comment": "Off topic"}}}
    assert mine["can_grade"] is False


def events(db):
    return [o.event_type for o in db.added if isinstance(o, OutboxEvent)]


def test_an_override_makes_a_pending_total_final_and_sends_graded_once(client, db, graded):
    override = {"score": 55, "reason": "Appeal upheld by the panel"}
    res = client.put("/submissions/500/grading", headers=REVIEWER, json={"override": override})
    assert res.status_code == 200, res.text
    assert graded.score == 55 and graded.scores["pending"] == [103]
    assert events(db) == ["submission.graded"]

    # the essay is marked afterwards: the total stays, and nothing goes out again
    res = client.put("/submissions/500/grading", headers=REVIEWER, json={
        "questions": {"103": {"points": 2}}, "override": override,
    })
    assert res.status_code == 200, res.text
    assert graded.score == 55 and graded.scores["pending"] == []
    assert events(db) == ["submission.graded"]


def test_grading_that_leaves_an_answer_pending_sends_no_graded(client, db, graded):
    res = client.put("/submissions/500/grading", headers=REVIEWER, json={
        "questions": {"101": {"points": 1}, "103": {"comment": "Still reading"}},
    })
    assert res.status_code == 200, res.text
    assert graded.scores["pending"] == [103]
    assert events(db) == []


def test_respondents_see_no_grading_before_results_are_revealed(client, graded):
    client.put("/submissions/500/grading", headers=REVIEWER, json={"questions": {"103": {"comment": "Hm"}}})
    assert client.get("/submissions/500/detail", headers=RESPONDENT).json()["grading"] is None


def test_regrading_by_hand_keeps_who_graded_an_unchanged_mark(client, graded):
    client.put("/submissions/500/grading", headers=REVIEWER, json={"questions": {"103": {"points": 2}}})
    first = dict(graded.grading["questions"]["103"])
    other = employee_token(id=11, permissions=["submissions:read"], unit_id=1, assigned_unit_ids=[1])
    client.put("/submissions/500/grading", headers=other, json={
        "questions": {"103": {"points": 2}, "101": {"comment": "Right"}},
    })
    assert graded.grading["questions"]["103"] == first
    assert graded.grading["questions"]["101"]["by"] == 11


@pytest.mark.parametrize("body, status, code", [
    ({"questions": {"103": {"points": 4}}}, 422, "submissions.grade_points_too_high"),
    ({"questions": {"999": {"points": 1}}}, 422, "submissions.grade_unknown_question"),
    ({"override": {"score": 101, "reason": "x"}}, 422, None),
    ({"override": {"score": 50, "reason": "  "}}, 422, None),
])
def test_bad_grading_is_refused(client, graded, body, status, code):
    res = client.put("/submissions/500/grading", headers=REVIEWER, json=body)
    assert res.status_code == status
    if code:
        assert res.json()["error"] == code
    assert graded.grading is None


@pytest.mark.parametrize("headers, status", [
    (employee_token(id=9, permissions=["forms:read"]), 403),
    (RESPONDENT, 403),  # answering it isn't reviewing it
    (customer_token(), 401),  # customers don't sign in: they answer by link
    # another organisation's admin: it doesn't exist for them
    (employee_token(id=9, organisation_id=99, is_admin=True), 404),
])
def test_only_the_forms_reviewers_can_grade(client, graded, headers, status):
    res = client.put("/submissions/500/grading", headers=headers, json={"questions": {"103": {"points": 1}}})
    assert res.status_code == status
    assert graded.grading is None


def test_a_reviewer_cant_grade_their_own_response(client, graded):
    """An admin who took the exam (submission 500 is employee 2's) can't
    mark it, nor override their own score."""
    own = employee_token(id=2, is_admin=True)
    for body in ({"questions": {"103": {"points": 2}}}, {"override": {"score": 100, "reason": "mine"}}):
        res = client.put("/submissions/500/grading", headers=own, json=body)
        assert res.status_code == 403 and res.json()["error"] == "submissions.grade_own", res.text
    assert graded.grading is None
    # nor is the grading form offered to them
    detail = client.get("/submissions/500/detail", headers=own)
    assert detail.status_code == 200 and detail.json()["can_grade"] is False
    assert client.get("/submissions/500/detail", headers=REVIEWER).json()["can_grade"] is True


def test_only_finished_scored_responses_with_current_scores_can_be_graded(client, graded):
    body = {"questions": {"101": {"points": 1}}}
    graded.status = "in_progress"
    assert client.put("/submissions/500/grading", headers=REVIEWER, json=body).json()["error"] == "submissions.not_finalized"
    graded.status = "submitted"
    graded.scores = None  # a score kept from older rules (E1.6)
    assert client.put("/submissions/500/grading", headers=REVIEWER, json=body).json()["error"] == "submissions.legacy_score"


def test_an_unscored_questionnaire_cant_be_graded(client, graded):
    graded.form.type = "questionnaire"
    res = client.put("/submissions/500/grading", headers=REVIEWER, json={"questions": {"101": {"points": 1}}})
    assert (res.status_code, res.json()["error"]) == (409, "submissions.not_scored")


def test_an_edit_drops_marks_on_changed_answers():
    grading = {"questions": {"101": {"points": 1}, "103": {"points": 2}},
               "override": {"score": 90, "reason": "x"}}
    kept = subs_service._grading_after_edit(grading, {"101": "A", "103": "old"}, {"101": "A", "103": "new"})
    assert kept == {"questions": {"101": {"points": 1}}}
    assert subs_service._grading_after_edit(grading, {"101": "A"}, {"101": "A"}) == grading


# ── T2.4.7 fixing the answer key and regrading ───────────────────────────────

@pytest.fixture
def two_versions(monkeypatch):
    """An exam whose version 2 fixes question 101's answer (A to B) and its
    weight. Version 1 still has the old key."""
    form = make_form(published=False)
    v1 = republish(form)
    form.fields[0].right_answer = "B"
    form.fields[0].score_weight = 2.0
    form.scoring = {"pass_mark": 50}
    v2 = republish(form)
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form if fid == form.id else None)
    monkeypatch.setattr(forms_repo, "list_versions", lambda db, fid: [v2, v1])
    dispatched = []
    monkeypatch.setattr("common.worker.dispatch.dispatch", lambda name, **kw: dispatched.append((name, kw)))
    return form, v1, v2, dispatched


def test_a_regrade_gives_older_versions_the_current_key_and_regrades_in_the_worker(client, db, two_versions):
    form, v1, v2, dispatched = two_versions
    res = client.post("/forms/7/regrade", headers=CREATOR)
    assert res.status_code == 202, res.text
    assert res.json() == {"version": 2, "versions_fixed": [1], "questions": ["k101"]}
    fixed = next(f for f in v1.snapshot["fields"] if f["key"] == "k101")
    assert (fixed["right_answer"], fixed["score_weight"]) == ("B", 2.0)
    assert v1.snapshot["scoring"] == {"pass_mark": 50}
    assert dispatched == [("results.rebuild", {"form_id": 7, "update_score": True, "keep_legacy": True})]
    [log] = audits(db, "form.regraded")
    assert log.data["versions_fixed"] == [1] and db.commits == 1


def test_a_regrade_leaves_a_question_whose_choices_changed(two_versions):
    form, v1, v2, _ = two_versions
    old = v1.snapshot
    old["fields"][0]["options"] = ["A", "C"]
    fixed, changed = forms_service._with_current_key(old, v2.snapshot)
    assert fixed["fields"][0]["right_answer"] == "A" and "k101" not in changed


@pytest.mark.parametrize("headers, status", [
    (employee_token(id=9, permissions=["forms:read"]), 403),
    (employee_token(id=9, permissions=["submissions:read"]), 403),
    (employee_token(id=9, permissions=["forms:update"]), 202),
    (employee_token(id=1, organisation_id=99, is_admin=True), 404),
])
def test_who_can_regrade(client, two_versions, headers, status):
    _, _, _, dispatched = two_versions
    assert client.post("/forms/7/regrade", headers=headers).status_code == status
    assert bool(dispatched) is (status == 202)


def test_an_unscored_or_unpublished_form_cant_be_regraded(client, monkeypatch):
    survey = make_form(type="questionnaire")
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: survey)
    res = client.post("/forms/7/regrade", headers=CREATOR)
    assert (res.status_code, res.json()["error"]) == (409, "forms.regrade_not_scored")
    draft = make_form(published=False)
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: draft)
    res = client.post("/forms/7/regrade", headers=CREATOR)
    assert (res.status_code, res.json()["error"]) == (409, "forms.regrade_unpublished")


def test_a_regrade_keeps_scores_from_older_rules(db, monkeypatch):
    monkeypatch.setattr(results_repo, "delete_values", lambda db, sid: None)
    monkeypatch.setattr(results_repo, "add_values", lambda db, rows: None)
    monkeypatch.setattr(results_repo, "unit_of_values", lambda db, sid: 1)
    form = make_form()
    legacy = make_submission(form, status="submitted", answers={"101": "A"}, score=1.0, scores=None)
    assert subs_service.regrade_submission(db, legacy, update_score=True, keep_legacy=True) == "differs"
    assert legacy.score == 1.0 and legacy.scores is None
    current = make_submission(form, id=501, status="submitted", answers={"101": "B"}, score=25.0,
                              scores={"total": 25.0})
    assert subs_service.regrade_submission(db, current, update_score=True, keep_legacy=True) == "changed"
    assert current.score == 0.0


def test_a_regrade_keeps_what_graders_entered(db, monkeypatch):
    monkeypatch.setattr(results_repo, "delete_values", lambda db, sid: None)
    monkeypatch.setattr(results_repo, "add_values", lambda db, rows: None)
    monkeypatch.setattr(results_repo, "unit_of_values", lambda db, sid: 1)
    form = essay_exam()
    sub = make_submission(form, status="submitted", answers={"101": "A", "103": "essay"}, score=100.0,
                          scores={"total": 100.0}, grading={"questions": {"103": {"points": 3}}})
    subs_service.regrade_submission(db, sub, update_score=True)
    assert sub.score == pytest.approx(100.0) and sub.scores["manual"] == [103]


def test_duplicating_copies_the_scoring(client, monkeypatch):
    form = make_form(type="questionnaire", scoring={"enabled": True, "pass_mark": 60})
    form.fields[0].scoring = None
    form.fields[1].type, form.fields[1].scoring = "nps", {"reverse": True}
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form if fid == form.id else None)
    copied = {}

    def create_form(db, *, data, fields, created_by, before_commit=None):
        copied.update(data=data, fields=fields)
        copy = Form(**data, id=42, created_by=created_by, created_at=form.created_at, is_archived=False)
        copy.fields = [FormField(id=950 + i, **f) for i, f in enumerate(fields)]
        return copy

    monkeypatch.setattr(forms_repo, "create_form", create_form)
    monkeypatch.setattr(forms_repo, "form_has_submissions", lambda db, fid: False)
    assert client.post("/forms/7/duplicate", headers=CREATOR).status_code == 201
    assert copied["data"]["scoring"] == {"enabled": True, "pass_mark": 60}
    assert copied["fields"][1]["scoring"] == {"reverse": True}


def test_restoring_a_version_restores_its_scoring(client, monkeypatch):
    form = make_form(type="questionnaire", published=False, scoring={"enabled": True})
    form.fields[1].type, form.fields[1].scoring = "nps", {"reverse": True}
    v1 = republish(form)
    # the draft moves on, then goes back to version 1
    form.scoring, form.fields[1].scoring = None, None
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form)
    monkeypatch.setattr(forms_repo, "get_version", lambda db, fid, n: v1 if n == 1 else None)
    monkeypatch.setattr(forms_repo, "form_has_submissions", lambda db, fid: False)
    assert client.post("/forms/7/versions/1/restore", headers=CREATOR).status_code == 200
    assert form.scoring == {"enabled": True}
    assert form.fields[1].scoring == {"reverse": True}
