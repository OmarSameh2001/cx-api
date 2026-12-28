"""E2.8: short-answer grading in Arabic and English. Text normalisation, word
overlap, contradictions, the policy for them, a model that can't be reached,
which marks a regrade changes, and what respondents see of it. The model
itself is never loaded here: `scripts.py grading:eval` measures it."""

import time
from datetime import datetime, timezone

import pytest

from common.services.text_scoring import embeddings, scorer
from common.services.text_scoring.contradictions import negation_differs, numbers_differ, only_a_quantity
from common.services.text_scoring.embeddings import ModelUnavailable
from common.services.text_scoring.evaluation.evaluate import REQUIRED, evaluate, load_cases, shortfalls
from common.services.text_scoring.lexical import word_overlap
from common.services.text_scoring.normalise import content_stems, is_arabic, normalise
from common.services.text_scoring.scorer import GRADER_VERSION, Comparison
from common.worker.registry import JOBS
from config import GradingEnv
from modules.audit.model import AuditEvent
from modules.events.model import OutboxEvent
from modules.results import repository as results_repo
from modules.submissions import repository as subs_repo
from modules.submissions import service as subs_service
from modules.submissions import text_grading
from modules.submissions.text_grading import MismatchPolicy, TextMark
from tests.conftest import employee_token, make_form, make_submission, republish
from tests.test_scoring import q

# reviews unit 1, where the responses below count (M5)
REVIEWER = employee_token(id=9, permissions=["submissions:read"], unit_id=1, assigned_unit_ids=[1])
RESPONDENT = employee_token(id=2)


# ── normalisation ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("typed, same_as", [
    ("القَاهِرَة", "القاهره"),          # diacritics, taa marbuta
    ("إلى أحمد", "الي احمد"),          # hamzas, alef maqsura
    ("الـــقاهرة", "القاهره"),          # tatweel
    ("١٤ يومًا", "14 يوما"),            # Arabic-Indic digits
    ("۱۴", "14"),                       # Persian digits
    ("ﺍﻟﻘﺎﻫﺮﺓ", "القاهره"),             # presentation forms, as PDFs paste them
    ("‏Cairo‎", "cairo"),     # direction marks
    ("کتاب", "كتاب"),                   # a Persian keyboard's kaf
    ("DON’T", "don't"),
])
def test_one_spelling_for_the_same_words(typed, same_as):
    assert normalise(typed) == same_as


def test_stems_drop_articles_endings_and_filler():
    assert content_stems("الشكوى") == content_stems("للشكوى") == content_stems("والشكوى")
    assert content_stems("the customers are apologising") == content_stems("customer apologised")
    # nothing but filler keeps its words
    assert content_stems("to be") == ["to", "be"]
    assert is_arabic("أبلغ قسم ال IT") and not is_arabic("the IT قسم department")


# ── word overlap ──────────────────────────────────────────────────────────────

def test_arabic_words_count():
    assert word_overlap("مدير الفرع", "مدير الفرع") == pytest.approx(1.0)
    assert word_overlap("الامانه والصدق", "الصدق والأمانة") == pytest.approx(1.0)
    assert word_overlap("زيادة الأرباح", "رضا العملاء") == 0.0


def test_repeating_a_word_earns_nothing_more():
    reference = "fire exit stairs lift alarm"
    once = word_overlap("fire", reference)
    assert word_overlap("fire " * 10, reference) < once + 0.01 < 0.4


def test_a_typo_counts_for_most_of_the_word_but_never_a_number():
    assert 0.7 < word_overlap("مسؤلية", "مسؤولية") <= 1.0
    assert 0.7 < word_overlap("complint", "complaint") <= 1.0
    assert word_overlap("1450", "1451") == 0.0


# ── contradictions ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("answer, reference, differs", [
    ("30 days", "14 days", True),
    ("٣٠ يوما", "14 يوما", True),
    ("١٤ يوم", "14 يوما", False),
    ("two weeks", "14 days", False),            # the same length
    ("أسبوعين", "14 يوما", False),
    ("يوم واحد", "24 ساعة", False),
    ("one day", "within 24 hours", False),
    ("14", "14 days", False),                   # its unit left out
    ("7 days", "7 working days", True),         # not the same length
    ("seven working days", "7 working days", False),
    ("as soon as possible", "14 days", False),  # left out: not a contradiction
    ("14 days, or 20 for members", "14 days", False),
    ("1,000", "1000", False),
    ("١٬٠٠٠", "1000", False),
    ("5%", "15%", True),
    ("8 صباحا", "9 صباحا", True),
])
def test_another_number(answer, reference, differs):
    assert numbers_differ(answer, reference) is differs


@pytest.mark.parametrize("answer, reference, differs", [
    ("لا نعتذر للعميل", "نعتذر للعميل", True),
    ("ولا نعتذر", "نعتذر", True),
    ("مايروحش للمدير", "يروح للمدير", True),
    ("لا تشارك كلمة المرور", "لا تعط كلمة المرور لأحد", False),
    ("لا بد من الاعتذار", "يجب الاعتذار", False),
    ("Don't share it", "Never share it", False),
    ("Returns are not allowed", "Returns are allowed", True),
    ("they can't return it", "they can return it", True),
    ("no later than Monday", "by Monday", False),
    # "without" denies a part, which can be said another way
    ("don't interrupt", "listen without interrupting", False),
    ("نسمعه للآخر", "نستمع دون مقاطعة", False),
])
def test_the_opposite(answer, reference, differs):
    assert negation_differs(answer, reference) is differs


def test_a_reference_that_is_only_a_quantity():
    assert only_a_quantity("15%") and only_a_quantity("14 يوما") and only_a_quantity("7 working days")
    assert not only_a_quantity("VAT is 15%") and not only_a_quantity("Cairo")


# ── the scorer ────────────────────────────────────────────────────────────────

@pytest.fixture
def similar(monkeypatch):
    """The model's similarity, set by the test; counts its calls."""
    state = {"value": 0.5, "calls": 0}

    def similarity(answer, reference):
        state["calls"] += 1
        if isinstance(state["value"], Exception):
            raise state["value"]
        return state["value"]

    monkeypatch.setattr(scorer, "similarity", similarity)
    return state


def test_the_same_words_need_no_model(similar):
    for answer, reference in [("القَاهِرَة.", "القاهرة"), ("Cairo!", "cairo"), ("14  يوما", "14  يوما"), ("١٥٪", "15%")]:
        assert scorer.compare(answer, reference) == Comparison(1.0)
    assert similar["calls"] == 0


def test_blank_earns_nothing(similar):
    assert scorer.compare("  ", "x").share == scorer.compare("x", "").share == 0.0


def test_punctuation_isnt_ignored_where_it_makes_the_number(similar):
    similar["value"] = 0.0
    assert scorer.compare("15", "1.5").share == 0.0


def test_an_unrelated_answer_earns_nothing_and_a_paraphrase_everything(similar):
    similar["value"] = 0.35
    assert scorer.compare("abc", "The branch manager decides").share == 0.0
    similar["value"] = 0.95
    assert scorer.compare("abc", "The branch manager decides").share == 1.0


def test_another_number_where_only_the_number_was_asked_earns_nothing(similar):
    assert scorer.compare("1987", "1990") == Comparison(0.0, number_mismatch=True)
    similar["value"] = 1.0
    found = scorer.compare("The period is 30 days", "The period is 14 days")
    assert found.number_mismatch and found.share > 0.9


def test_a_not_in_an_unrelated_sentence_flags_nothing(similar):
    assert not scorer.compare("don't be late", "arrive on time").negation_mismatch
    assert scorer.compare("do not escalate it", "escalate it").negation_mismatch


# ── the policy ────────────────────────────────────────────────────────────────

NUMBER = Comparison(0.9, number_mismatch=True)
NEGATION = Comparison(0.9, negation_mismatch=True)


@pytest.fixture
def found(monkeypatch):
    """What the scorer finds in every answer."""
    state = {"value": Comparison(0.5), "calls": []}

    def compare(answer, reference):
        state["calls"].append(answer)
        if isinstance(state["value"], Exception):
            raise state["value"]
        return state["value"]

    monkeypatch.setattr(text_grading, "compare", compare)
    return state


@pytest.mark.parametrize("comparison, policy, share, flag", [
    (Comparison(0.9), MismatchPolicy(), 0.9, None),
    (NUMBER, MismatchPolicy(), 0.3, "number"),
    (NEGATION, MismatchPolicy(), 0.3, "negation"),
    (NUMBER, MismatchPolicy(cap=0.0), 0.0, "number"),
    (Comparison(0.1, number_mismatch=True), MismatchPolicy(), 0.1, "number"),  # a cap never adds
    (NUMBER, MismatchPolicy(number="review"), None, "number"),
    (NUMBER, MismatchPolicy(number="off"), 0.9, None),
    (NEGATION, MismatchPolicy(number="review"), 0.3, "negation"),  # each has its own
    (Comparison(0.9, True, True), MismatchPolicy(negation="review"), None, "negation"),
    (Comparison(0.9, True, True), MismatchPolicy(number="off"), 0.3, "negation"),
])
def test_what_becomes_of_a_contradiction(found, comparison, policy, share, flag):
    found["value"] = comparison
    assert text_grading.mark("a", "b", policy) == TextMark(share=share, flag=flag)


def test_the_systems_defaults_come_from_the_environment(monkeypatch):
    assert text_grading.policy_for(10) == MismatchPolicy("cap", "cap", 0.3)
    monkeypatch.setattr(GradingEnv, "GRADING_NEGATION_MISMATCH", "review")
    monkeypatch.setattr(GradingEnv, "GRADING_MISMATCH_CAP", 0.1)
    assert text_grading.policy_for(10) == MismatchPolicy("cap", "review", 0.1)


def test_a_bad_setting_is_ignored_not_fatal(monkeypatch):
    monkeypatch.setattr(GradingEnv, "GRADING_NUMBER_MISMATCH", "explode")
    monkeypatch.setattr(GradingEnv, "GRADING_MISMATCH_CAP", 7.0)
    assert text_grading.policy_for(10) == MismatchPolicy("cap", "cap", 0.3)


def test_one_organisations_policy_never_reaches_another(monkeypatch, found):
    monkeypatch.setattr(text_grading, "_sources", [])
    text_grading.policy_source(lambda org: {"number": "review", "nonsense": 1} if org == 10 else None)
    text_grading.policy_source(lambda org: {"cap": 0.05} if org == 11 else {})
    assert text_grading.policy_for(10) == MismatchPolicy("review", "cap", 0.3)
    assert text_grading.policy_for(11) == MismatchPolicy("cap", "cap", 0.05)
    assert text_grading.policy_for(None) == MismatchPolicy("cap", "cap", 0.3)
    # grading reads it from the form's own organisation
    found["value"] = NUMBER
    ours, theirs = text_form(), text_form(organisation_id=11)
    assert subs_service.grade(ours, ANSWERS).pending == [103]
    assert subs_service.grade(theirs, ANSWERS).questions[103] == (pytest.approx(0.15), 3.0)


# ── a model that can't be reached ─────────────────────────────────────────────

@pytest.fixture
def no_model(monkeypatch):
    for name, value in {"_model": None, "_loader": None, "_failed_at": None, "_started_at": 0.0, "_asked_at": None}.items():
        monkeypatch.setattr(embeddings, name, value)
    embeddings._reference_vector.cache_clear()


def test_a_model_that_fails_to_load_is_not_tried_again_at_once(no_model, monkeypatch):
    tries = []

    def build():
        tries.append(1)
        raise OSError("no network")

    monkeypatch.setattr(embeddings, "_build", build)
    for _ in range(3):
        with pytest.raises(ModelUnavailable):
            embeddings.similarity("a", "b")
    assert len(tries) == 1
    monkeypatch.setattr(GradingEnv, "GRADING_MODEL_RETRY_SECONDS", 0.0)
    with pytest.raises(ModelUnavailable):
        embeddings.similarity("a", "b")
    assert len(tries) == 2


def test_a_slow_load_holds_a_whole_form_up_once(no_model, monkeypatch):
    monkeypatch.setattr(embeddings, "_build", lambda: time.sleep(1.0))
    monkeypatch.setattr(GradingEnv, "GRADING_MODEL_WAIT_SECONDS", 0.2)
    started = time.monotonic()
    for _ in range(10):
        with pytest.raises(ModelUnavailable):
            embeddings.similarity("a", "b")
    assert time.monotonic() - started < 0.8


def test_the_model_can_be_switched_off(no_model, monkeypatch):
    monkeypatch.setattr(GradingEnv, "GRADING_MODEL_ENABLED", False)
    monkeypatch.setattr(embeddings, "_build", lambda: pytest.fail("loaded"))
    with pytest.raises(ModelUnavailable):
        embeddings.similarity("a", "b")


def test_similarity_is_the_cosine_and_references_are_embedded_once(no_model, monkeypatch):
    import numpy as np

    calls = []

    class Model:
        vectors = {"a": [1.0, 0.0], "same": [2.0, 0.0], "opposite": [-1.0, 0.0], "half": [1.0, 3 ** 0.5]}

        def embed(self, texts):
            calls.extend(texts)
            return iter([np.array(self.vectors[t]) for t in texts])

    monkeypatch.setattr(embeddings, "_model", Model())
    assert embeddings.similarity("same", "a") == pytest.approx(1.0)
    assert embeddings.similarity("half", "a") == pytest.approx(0.5)
    assert embeddings.similarity("opposite", "a") == 0.0
    assert calls.count("a") == 1
    with pytest.raises(ModelUnavailable):  # a crash in the model isn't a crash in the submit
        embeddings.similarity("unknown", "a")


# ── in a submission's score ───────────────────────────────────────────────────

ANSWERS = {"101": "A", "103": "لا نعتذر"}


def text_form(**overrides):
    form = make_form(published=False, sections=None, scoring={"pass_mark": 50}, **overrides)
    form.fields = [form.fields[0], q(103, "text", weight=3.0, right_answer="نعتذر")]
    form.fields[0].section_id = None
    republish(form)
    return form


def submitted(form, answers=None, **overrides):
    answers = answers or dict(ANSWERS)
    sub = make_submission(form, status="submitted", answers=answers,
                          submitted_at=datetime(2026, 1, 2, tzinfo=timezone.utc), **overrides)
    result = subs_service.grade(form, answers)
    sub.score, sub.scores = result.total, result.as_json(form)
    return sub


@pytest.fixture
def stubs(monkeypatch):
    monkeypatch.setattr(subs_repo, "save", lambda db, s: s)
    monkeypatch.setattr(results_repo, "delete_values", lambda db, sid: None)
    monkeypatch.setattr(results_repo, "add_values", lambda db, rows: None)
    monkeypatch.setattr(results_repo, "unit_of_values", lambda db, sid: 1)

    def use(sub):
        monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub if sid == sub.id else None)
        return sub

    return use


def events_of(db):
    return [o.event_type for o in db.added if isinstance(o, OutboxEvent)]


def test_a_mark_is_stored_with_the_grader_that_gave_it(found):
    found["value"] = Comparison(0.8)
    sub = submitted(text_form())
    assert sub.score == pytest.approx((1 + 2.4) / 4 * 100)
    assert sub.scores["text"] == {"103": {"share": 0.8, "grader": GRADER_VERSION}}


def test_a_form_without_written_answers_stores_nothing_new(found):
    assert "text" not in subs_service.grade(make_form(), {"101": "A"}).as_json(make_form())


def test_without_the_model_the_answer_waits_and_the_submit_goes_through(found):
    found["value"] = ModelUnavailable("down")
    sub = submitted(text_form())
    assert sub.scores["pending"] == [103] and sub.scores["passed"] is None
    assert sub.scores["text"]["103"] == {"share": None, "grader": GRADER_VERSION, "flag": "unavailable"}
    assert sub.score == pytest.approx(100.0)  # the choice alone
    assert not subs_service._score_is_final(sub)


def test_a_grader_can_mark_an_answer_the_model_wasnt_there_for(client, db, found, stubs):
    found["value"] = ModelUnavailable("down")
    sub = stubs(submitted(text_form()))
    res = client.put("/submissions/500/grading", headers=REVIEWER, json={"questions": {"103": {"points": 3}}})
    assert res.status_code == 200, res.text
    assert sub.scores["pending"] == [] and sub.score == pytest.approx(100.0)
    assert events_of(db) == ["submission.graded"]


def test_saving_other_points_keeps_the_marks_an_older_grader_gave(client, found, stubs):
    found["value"] = Comparison(0.8)
    sub = stubs(submitted(text_form()))
    del sub.scores["text"]  # as scores were stored before E2.8
    found["value"] = Comparison(0.1)
    found["calls"].clear()
    res = client.put("/submissions/500/grading", headers=REVIEWER, json={"questions": {"101": {"points": 0.5}}})
    assert res.status_code == 200, res.text
    assert found["calls"] == []  # not marked again
    assert sub.score == pytest.approx((0.5 + 2.4) / 4 * 100)
    assert sub.scores["text"]["103"] == {"share": pytest.approx(0.8), "grader": text_grading.UNVERSIONED}


def test_taking_points_back_returns_the_answers_own_mark(client, found, stubs):
    found["value"] = Comparison(0.8)
    sub = stubs(submitted(text_form()))
    found["value"] = Comparison(0.1)
    for body, expected in [({"103": {"points": 0}}, 25.0), ({}, 85.0)]:
        assert client.put("/submissions/500/grading", headers=REVIEWER, json={"questions": body}).status_code == 200
        assert sub.score == pytest.approx(expected)


def test_an_answer_sent_to_review_stays_there_when_other_points_are_saved(client, found, stubs, monkeypatch):
    monkeypatch.setattr(GradingEnv, "GRADING_NEGATION_MISMATCH", "review")
    found["value"] = NEGATION
    sub = stubs(submitted(text_form()))
    assert sub.scores["pending"] == [103]
    found["value"] = Comparison(1.0)
    client.put("/submissions/500/grading", headers=REVIEWER, json={"questions": {"101": {"points": 0.5}}})
    assert sub.scores["pending"] == [103]


def test_only_a_regrade_marks_again_with_todays_grader(db, found, stubs):
    found["value"] = Comparison(0.8)
    sub = submitted(text_form())
    sub.scores["text"]["103"]["grader"] = 1
    found["value"] = Comparison(0.4)
    # a backfill rewrites rows; the score and its marks stay
    assert subs_service.regrade_submission(db, sub, update_score=False) == "same"
    assert sub.score == pytest.approx(85.0) and sub.scores["text"]["103"]["grader"] == 1
    # a regrade replaces them, and says so in the audit log
    assert subs_service.regrade_submission(db, sub, update_score=True) == "changed"
    assert sub.score == pytest.approx((1 + 1.2) / 4 * 100)
    assert sub.scores["text"]["103"] == {"share": 0.4, "grader": GRADER_VERSION}
    [log] = [o for o in db.added if isinstance(o, AuditEvent)]
    assert log.action == "submission.score_changed"


def test_a_regrade_without_the_model_changes_nothing(db, found, stubs):
    found["value"] = Comparison(0.8)
    sub = submitted(text_form())
    before = dict(sub.scores)
    found["value"] = ModelUnavailable("down")
    with pytest.raises(ModelUnavailable):
        subs_service.regrade_submission(db, sub, update_score=True)
    assert sub.score == pytest.approx(85.0) and sub.scores == before and db.added == []


def test_an_edit_marks_only_the_answers_it_changed(found):
    found["value"] = Comparison(0.8)
    form = text_form()
    sub = submitted(form)
    assert subs_service._kept_marks(sub, form, {"101": "B", "103": "لا نعتذر"})[103].share == 0.8
    assert subs_service._kept_marks(sub, form, {"101": "A", "103": "نعتذر"}) == {}
    assert subs_service._kept_marks(sub, form, {"101": "A"}) == {}


def test_kept_marks_survive_odd_stored_scores(found):
    form = text_form()
    sub = submitted(form)
    for scores in (None, {}, {"scored": False}, {"scored": True}, {"scored": True, "text": {"103": "x"}},
                   {"scored": True, "text": {"103": {"share": True}}},
                   {"scored": True, "questions": [{"field_id": 103, "score": 0, "max": 0}]}):
        sub.scores = scores
        assert subs_service._kept_marks(sub, form, ANSWERS) == {}


# ── what respondents see ──────────────────────────────────────────────────────

def test_what_the_grader_noticed_is_for_reviewers(client, found, stubs):
    found["value"] = NEGATION
    stubs(submitted(text_form(), results_revealed=True))
    theirs = client.get("/submissions/500/detail", headers=RESPONDENT).json()
    assert theirs["scores"]["total"] == pytest.approx((1 + 0.9) / 4 * 100)
    assert "text" not in theirs["scores"] and "negation" not in str(theirs)
    ours = client.get("/submissions/500/detail", headers=REVIEWER).json()
    assert ours["scores"]["text"]["103"]["flag"] == "negation"
    other_org = employee_token(id=77, organisation_id=99, permissions=["submissions:read"])
    assert client.get("/submissions/500/detail", headers=other_org).status_code == 404


# ── the retry job ─────────────────────────────────────────────────────────────

@pytest.fixture
def waiting(found, stubs, monkeypatch):
    found["value"] = ModelUnavailable("down")
    subs = [submitted(text_form(), id=i) for i in (500, 501)]
    for s in subs:
        stubs(s)
    by_id = {s.id: s for s in subs}
    monkeypatch.setattr(subs_repo, "waiting_for_the_model", lambda db, since, limit: [500, 501, 502])
    monkeypatch.setattr(subs_repo, "lock_finalized", lambda db, sid: by_id.get(sid))
    return subs


def test_the_retry_marks_what_waited_once_the_model_is_back(db, found, waiting):
    found["value"] = Comparison(0.8)
    assert subs_service.retry_text_grading(db) == {"graded": 2, "waiting": 0}
    for s in waiting:
        assert s.score == pytest.approx(85.0) and s.scores["pending"] == []
    assert events_of(db) == ["submission.graded"] * 2
    assert db.commits == 2  # each in its own transaction


def test_the_retry_stops_at_the_first_while_the_model_is_still_away(db, found, waiting):
    found["calls"].clear()
    assert subs_service.retry_text_grading(db) == {"graded": 0, "waiting": 1}
    assert len(found["calls"]) == 1 and events_of(db) == [] and db.commits == 0
    assert waiting[0].scores["pending"] == [103]


def test_the_retry_leaves_points_a_grader_entered(db, found, waiting):
    waiting[0].grading = {"questions": {"103": {"points": 3.0, "comment": None}}}
    found["value"] = Comparison(0.0)
    subs_service.retry_text_grading(db)
    assert waiting[0].score == pytest.approx(100.0)


def test_the_retry_runs_on_a_schedule():
    assert JOBS["submissions.retry_text_grading"].every_seconds == GradingEnv.GRADING_RETRY_SECONDS


# ── the evaluation set ────────────────────────────────────────────────────────

def test_the_evaluation_set_is_well_formed():
    cases = load_cases()
    assert sum(len(c["answers"]) for c in cases) >= 120
    assert {(c["language"], c["split"]) for c in cases} == {
        (language, split) for language in ("ar", "en") for split in ("tune", "held_out")
    }
    for c in cases:
        labels = {a["grade"] for a in c["answers"]}
        assert labels <= {0.0, 0.5, 1.0} and {0.0, 1.0} <= labels
        assert is_arabic(c["reference"]) == (c["language"] == "ar")
        texts = [normalise(a["text"]) for a in c["answers"]]
        assert len(texts) == len(set(texts)) or c["reference"] == "القاهرة"


def test_the_evaluation_measures_and_judges():
    labels = {(a["text"], c["reference"]): a["grade"] for c in load_cases() for a in c["answers"]}
    perfect = evaluate(lambda answer, reference: labels[answer, reference])
    assert shortfalls(perfect) == []
    assert all(r.error == 0 and r.right == r.ranking == 1 and r.wrong == 0 for r in perfect)
    generous = shortfalls(evaluate(lambda answer, reference: 1.0))
    assert len(generous) == 2 * len(REQUIRED)  # wrong answers and ranking, per language
    # only the held-out half is judged
    tuned = {(a["text"], c["reference"]) for c in load_cases() if c["split"] == "tune" for a in c["answers"]}
    assert shortfalls(evaluate(lambda a, r: 1.0 if (a, r) in tuned else labels[a, r])) == []
