"""E2.11 quick wins, batch C: a logic check (sections no route reaches and
other dead ends), rules that read a signed-in respondent's unit and role
(from the token only), and questions required only when a rule holds. The
shared browser/server examples for the last two are in
modules/forms/logic_cases.json (tests/test_form_logic.py runs them)."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from common.errors import AppError
from modules.customers import repository as customers_repo
from modules.forms import logic, logic_check
from modules.forms import repository as forms_repo
from modules.forms.dto import DryRunRequest, FormSettings, respondent_config, validate_question_config
from modules.forms.model import FormField
from modules.submissions import repository as subs_repo
from modules.submissions import service as subs_service
from modules.submissions.dto import RespondentForm
from modules.submissions.model import Submission
from tests.conftest import employee_token, make_form, make_submission, republish
from tests.test_form_logic import DETAILS, rows, stored, submit  # noqa: F401
from tests.test_form_logic import field_of

EDITOR = employee_token(id=1, permissions=["forms:read"])
NOBODY = employee_token(id=1, permissions=[])
OTHER_ORG = employee_token(id=1, organisation_id=99, permissions=["forms:read", "forms:update"])
EQ_UNIT_5 = {"==": [{"var": "respondent.unit"}, 5]}
EQ_ROLE_9 = {"==": [{"var": "respondent.role"}, 9]}
NEVER = {"==": [1, 2]}
ALWAYS = {"==": [1, 1]}


def sections(*specs):
    """Sections 1..n; each spec is the extra keys of that section."""
    return [{"id": i + 1, "order": i, "title": f"S{i + 1}", **spec} for i, spec in enumerate(specs)]


def form_of(secs, fields=None):
    return SimpleNamespace(
        type="questionnaire", sections=secs,
        fields=[field_of(f) for f in (fields if fields is not None else [{"id": s["id"], "section_id": s["id"]} for s in secs])],
    )


def codes(warnings):
    return sorted((w.code, w.section_id, w.field_id) for w in warnings)


# ── T2.11.12 the logic check ─────────────────────────────────────────────────────

def test_a_form_without_dead_ends_has_no_warnings():
    secs = sections({"routes": [{"when": {"==": [{"var": "q.k1"}, "A"]}, "to": 3}]}, {}, {})
    assert logic_check.check_form(form_of(secs, [{"id": 1, "section_id": 1}, {"id": 2, "section_id": 2}, {"id": 3, "section_id": 3}])) == []


def test_a_form_with_no_sections_has_only_question_warnings():
    form = form_of(None, [{"id": 1}, {"id": 2, "visible_if": NEVER}])
    assert codes(logic_check.check_form(form)) == [("question_never_shown", None, 2)]


def test_a_section_a_route_always_jumps_over_is_unreached():
    secs = sections({"routes": [{"when": ALWAYS, "to": 3}]}, {}, {})
    assert ("unreached_section", 2, None) in codes(logic_check.check_form(form_of(secs)))


def test_a_section_after_an_end_is_unreached():
    secs = sections({"next_section_id": "end"}, {}, {})
    got = codes(logic_check.check_form(form_of(secs)))
    assert ("unreached_section", 2, None) in got and ("unreached_section", 3, None) in got


def test_a_conditional_route_is_enough_to_reach_a_section():
    secs = sections({"next_section_id": "end", "routes": [{"when": {"==": [{"var": "q.k1"}, "A"]}, "to": 2}]}, {})
    assert not [w for w in logic_check.check_form(form_of(secs)) if w.code == "unreached_section"]


def test_the_fall_through_reaches_the_next_section():
    assert logic_check.check_form(form_of(sections({}, {}, {}))) == []


def test_a_route_that_never_holds_and_one_after_a_route_that_always_does():
    secs = sections({"routes": [{"when": NEVER, "to": 2}, {"when": ALWAYS, "to": 3}, {"when": {"var": "q.k1"}, "to": "end"}]}, {}, {})
    got = codes(logic_check.check_form(form_of(secs)))
    assert ("route_never_holds", 1, None) in got
    assert ("route_shadowed", 1, None) in got
    assert ("unreached_section", 2, None) in got


def test_old_branching_counts_as_routes():
    secs = sections({}, {}, {})
    fields = [{"id": 1, "section_id": 1, "branching": {"A": 3}}, {"id": 2, "section_id": 2}, {"id": 3, "section_id": 3}]
    # the default still reaches section 2, the branch reaches section 3
    assert logic_check.check_form(form_of(secs, fields)) == []


def test_a_rule_reading_a_question_that_is_gone_is_flagged():
    secs = sections({"routes": [{"when": {"==": [{"var": "q.gone"}, 1]}, "to": 2}]}, {})
    form = form_of(secs, [{"id": 1, "section_id": 1, "visible_if": {"==": [{"var": "q.k9"}, 1]},
                           "config": {"required_if": {"==": [{"var": "q.k7"}, 1]}}},
                          {"id": 2, "section_id": 2}])
    got = [(w.code, w.section_id, w.field_id, w.key) for w in logic_check.check_form(form)]
    assert ("rule_reads_missing", 1, None, "gone") in got
    assert ("rule_reads_missing", None, 1, "k9") in got
    assert ("rule_reads_missing", None, 1, "k7") in got


def test_an_empty_section_is_flagged():
    form = form_of(sections({}, {}), [{"id": 1, "section_id": 1}])
    assert ("section_empty", 2, None) in codes(logic_check.check_form(form))


def test_rules_on_the_respondent_are_not_dead_ends():
    secs = sections({"routes": [{"when": EQ_UNIT_5, "to": 3}]}, {}, {})
    assert not logic_check.check_form(form_of(secs))


@pytest.fixture
def served(monkeypatch):
    box = {}
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: box.get("form") if fid == 7 else None)
    return box


def test_the_endpoint_returns_the_warnings(client, served):
    form = served["form"] = make_form(type="questionnaire")
    form.sections[0]["routes"] = [{"when": ALWAYS, "to": "end"}]
    body = client.get("/forms/7/logic-check", headers=EDITOR).json()
    assert [(w["code"], w["section_id"]) for w in body["warnings"]] == [("unreached_section", 2)]


def test_the_published_version_can_be_checked_too(client, served):
    form = served["form"] = make_form(type="questionnaire")
    form.sections[0]["routes"] = [{"when": ALWAYS, "to": "end"}]
    # the published version is the one before the edit
    published = client.get("/forms/7/logic-check?version=published", headers=EDITOR).json()
    assert published["warnings"] == []
    form.current_version = None
    assert client.get("/forms/7/logic-check?version=published", headers=EDITOR).status_code == 409


@pytest.mark.parametrize("headers, status", [(EDITOR, 200), (NOBODY, 403), (OTHER_ORG, 404)])
def test_the_check_is_for_those_who_can_read_the_form_in_its_organisation(client, served, headers, status):
    served["form"] = make_form(type="questionnaire")
    assert client.get("/forms/7/logic-check", headers=headers).status_code == status


def test_a_missing_form_is_a_404(client, served):
    assert client.get("/forms/8/logic-check", headers=EDITOR).status_code == 404


def test_the_check_saves_nothing(client, served, db):
    served["form"] = make_form(type="questionnaire")
    client.get("/forms/7/logic-check", headers=EDITOR)
    assert (db.added, db.deleted, db.commits) == ([], [], 0)


# ── the path tester: the dry run takes a unit and a role to try as ───────────────

def dry(client, headers=EDITOR, **body):
    return client.post("/forms/7/dry-run", headers=headers, json={"version": "draft", **body})


def test_the_dry_run_follows_the_unit_and_role_it_is_given(client, served):
    form = served["form"] = make_form(type="questionnaire", published=False)
    form.sections[0]["routes"] = [{"when": EQ_UNIT_5, "to": "end"}]
    assert dry(client, answers={"k101": "A"}).json()["sections"] == [1, 2]
    assert dry(client, answers={"k101": "A"}, respondent={"unit": 5}).json()["sections"] == [1]
    assert dry(client, answers={"k101": "A"}, respondent={"unit": 6, "role": 9}).json()["sections"] == [1, 2]


@pytest.mark.parametrize("respondent", [{"unit": "5"}, {"unit": True}, {"unit": 0}, {"role": -1}, {"email": "x"}])
def test_the_dry_run_refuses_a_respondent_that_is_not_ids(client, served, respondent):
    served["form"] = make_form(type="questionnaire", published=False)
    assert dry(client, answers={}, respondent=respondent).status_code == 422


def test_the_dry_run_request_defaults_to_no_respondent():
    assert DryRunRequest().respondent.model_dump(exclude_none=True) == {}


# ── T2.11.13 rules read the respondent's unit and role ───────────────────────────

def test_respondent_references_parse_and_others_are_refused():
    assert logic.parse_ref("respondent.unit") == logic.Ref("respondent", "unit")
    assert logic.parse_ref("respondent.role") == logic.Ref("respondent", "role")
    for bad in ("respondent.email", "respondent.unit.1", "respondent", "Respondent.unit"):
        with pytest.raises(ValueError):
            logic.parse_ref(bad)


def test_a_rule_may_read_the_respondent_when_saved():
    fields = rows({}, {"visible_if": EQ_UNIT_5}, {"config": {"required_if": EQ_ROLE_9}})
    logic.validate_logic("questionnaire", None, fields)
    routed = sections({"routes": [{"when": {"and": [EQ_UNIT_5, EQ_ROLE_9]}, "to": 2}]}, {})
    logic.validate_logic("questionnaire", routed, [])


def test_a_rule_reading_something_else_about_the_respondent_is_refused():
    fields = rows({}, {"visible_if": {"==": [{"var": "respondent.email"}, "x"]}})
    with pytest.raises(AppError) as caught:
        logic.validate_logic("questionnaire", None, fields)
    assert caught.value.code == "forms.rule_unknown_reference"


def test_only_whole_unit_and_role_ids_are_read():
    assert logic.respondent_values({"unit": 5, "role": 9, "email": "x"}) == {"unit": 5, "role": 9}
    assert logic.respondent_values({"unit": True, "role": "9"}) == {}
    assert logic.respondent_values({"unit": 5.5}) == {}
    assert logic.respondent_values(None) == {} and logic.respondent_values("unit") == {}


def test_the_form_knows_when_its_rules_read_the_respondent():
    secs = sections({"routes": [{"when": EQ_UNIT_5, "to": 2}]}, {})
    assert logic.reads_respondent(form_of(secs))
    assert logic.reads_respondent(form_of(None, [{"id": 1, "visible_if": EQ_ROLE_9}]))
    assert logic.reads_respondent(form_of(None, [{"id": 1, "config": {"required_if": EQ_UNIT_5}}]))
    assert not logic.reads_respondent(form_of(None, [{"id": 1, "visible_if": {"==": [{"var": "q.k1"}, 1]}}]))
    assert not logic.reads_respondent(form_of(None, [{"id": 1}]))


def unit_form(**overrides):
    """A questionnaire whose first section is the last one for unit 5."""
    form = make_form(type="questionnaire", published=False, max_attempts=None, time_limit_minutes=None, **overrides)
    form.sections[0]["routes"] = [{"when": EQ_UNIT_5, "to": "end"}]
    form.fields[1].is_required = True
    republish(form)
    return form


def stub_employee(monkeypatch, form):
    real_create = subs_repo.create_submission

    def create(db, **kw):
        # what the database fills in
        made = real_create(db, **kw)
        made.started_at, made.results_revealed = datetime(2026, 1, 1, tzinfo=timezone.utc), False
        return made

    monkeypatch.setattr(subs_repo, "create_submission", create)
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form if fid == form.id else None)
    monkeypatch.setattr(subs_repo, "find_open_submission", lambda db, **kw: None)
    monkeypatch.setattr(subs_repo, "count_finalized_attempts", lambda db, **kw: 0)


def start(client, form, headers, **extra):
    return client.post("/submissions/start", headers=headers, json={"form_id": form.id, **extra})


def test_an_attempt_keeps_the_unit_and_role_from_the_token(client, db, monkeypatch):
    form = unit_form()
    stub_employee(monkeypatch, form)
    res = start(client, form, employee_token(id=2, unit_id=5, role_id=9))
    assert res.status_code == 201, res.text
    assert stored(db).question_order == {"respondent": {"unit": 5, "role": 9}}


def test_a_unit_or_role_sent_by_the_client_is_ignored(client, db, monkeypatch):
    form = unit_form()
    stub_employee(monkeypatch, form)
    res = start(client, form, employee_token(id=2, unit_id=6, role_id=None),
                respondent={"unit": 5, "role": 9}, unit_id=5, role_id=9, subject_unit_id=None)
    assert res.status_code == 201, res.text
    assert stored(db).question_order == {"respondent": {"unit": 6}}


def test_a_form_whose_rules_never_read_the_respondent_keeps_nothing():
    form = make_form(type="questionnaire")
    assert subs_service.respondent_snapshot(form, SimpleNamespace()) is None
    form = unit_form()
    employee = employee_token  # noqa: F841  (the tokens are checked through the routes above)
    from modules.auth.dto import CustomerPrincipal, EmployeePrincipal

    assert subs_service.respondent_snapshot(form, EmployeePrincipal(
        id=2, jti="j", organisation_id=10, unit_id=5, role_id=9)) == {"unit": 5, "role": 9}
    assert subs_service.respondent_snapshot(form, EmployeePrincipal(id=2, jti="j", organisation_id=10, unit_id=5)) == {"unit": 5}
    assert subs_service.respondent_snapshot(form, EmployeePrincipal(id=2, jti="j", organisation_id=10)) is None
    assert subs_service.respondent_snapshot(form, CustomerPrincipal(id=3, jti="j")) is None


def test_the_attempt_keeps_the_shuffled_order_next_to_the_respondent():
    from modules.submissions.service import _with_respondent

    assert _with_respondent(None, None) is None
    assert _with_respondent({"seed": 1}, None) == {"seed": 1}
    assert _with_respondent({"seed": 1}, {"unit": 5}) == {"seed": 1, "respondent": {"unit": 5}}


def attempt(form, **order):
    return make_submission(form, id=500, question_order=order or None, user_id=2)


def test_the_browser_is_sent_the_respondent_the_server_took_from_the_token(client, monkeypatch):
    form = unit_form()
    sub = attempt(form, respondent={"unit": 5, "role": 9})
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub if sid == 500 else None)
    body = client.get("/submissions/500/form", headers=employee_token(id=2, unit_id=5, role_id=9)).json()
    assert body["respondent"] == {"unit": 5, "role": 9}
    assert body["sections"][0]["routes"] == [{"when": EQ_UNIT_5, "to": "end"}]


def test_an_attempt_without_a_respondent_reads_as_empty_and_sends_nothing(client, monkeypatch):
    form = unit_form()
    sub = attempt(form)
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub)
    assert client.get("/submissions/500/form", headers=employee_token(id=2)).json()["respondent"] == {}
    # a form that doesn't read them sends no ids, even if the attempt has them
    plain = make_form(type="questionnaire")
    sub2 = attempt(plain, respondent={"unit": 5})
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub2)
    assert client.get("/submissions/500/form", headers=employee_token(id=2)).json()["respondent"] == {}


def test_submitting_follows_the_kept_unit_not_what_the_client_says(client, db, monkeypatch):
    form = unit_form()
    sub = attempt(form, respondent={"unit": 5})
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub)
    monkeypatch.setattr(subs_repo, "save", lambda db, s: s)
    monkeypatch.setattr(subs_repo, "count_responses", lambda db, fid: 0)
    # unit 5 ends after section 1: section 2's required question isn't asked, whatever is sent
    res = client.post("/submissions/500/submit", headers=employee_token(id=2, unit_id=6),
                      json={"answers": {"101": "A"}, "respondent": {"unit": 99}})
    assert res.status_code == 200, res.text
    assert sub.answers == {"101": "A"}


def test_another_unit_takes_the_other_path_and_must_answer(client, db, monkeypatch):
    form = unit_form()
    sub = attempt(form, respondent={"unit": 6})
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub)
    monkeypatch.setattr(subs_repo, "save", lambda db, s: s)
    monkeypatch.setattr(subs_repo, "count_responses", lambda db, fid: 0)
    res = client.post("/submissions/500/submit", headers=employee_token(id=2, unit_id=5),
                      json={"answers": {"101": "A"}})
    assert res.status_code == 422 and res.json()["error"] == "submissions.field_required"


def test_a_later_regrade_reads_the_unit_the_attempt_started_with():
    form = unit_form()
    sub = attempt(form, respondent={"unit": 5})
    assert subs_service.respondent_of(sub) == {"unit": 5}
    path = subs_service.path_of(form, {"101": "A"}, None, subs_service.respondent_of(sub))
    assert path.sections == [1]
    assert subs_service.respondent_of(attempt(form)) is None
    assert subs_service.respondent_of(make_submission(form, question_order={"seed": 3})) is None


def test_a_unit_from_another_organisation_never_matches():
    """The token's unit is the respondent's own, so a rule that names a unit of
    another organisation (an id this organisation's people don't have) holds for no one."""
    form = make_form(type="questionnaire", published=False)
    form.sections[0]["routes"] = [{"when": {"==": [{"var": "respondent.unit"}, 9001]}, "to": "end"}]
    for unit in (1, 5, 9000, 10):
        assert logic.walk(form, {}, None, {"unit": unit}).sections == [1, 2]
    assert logic.walk(form, {}, None, None).sections == [1, 2]


def test_a_public_link_has_no_unit_or_role(client, db, monkeypatch):
    form = unit_form()
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda d, t: form if t == "tok" else None)
    monkeypatch.setattr(subs_repo, "count_finalized_attempts", lambda d, **kw: 0)
    monkeypatch.setattr(customers_repo, "get_by_email", lambda d, **kw: None)
    served = client.get("/public/forms/tok").json()
    assert served["respondent"] == {}
    # the rule reads empty, so the route to "end" isn't taken and section 2 is asked
    assert submit(client, {"101": "A"}).json()["error"] == "submissions.field_required"
    # a client can't give itself one
    res = submit(client, {"101": "A"}, respondent={"unit": 5})
    assert res.status_code == 422 and res.json()["error"] == "submissions.field_required"
    assert submit(client, {"101": "A", "102": "x"}).status_code == 201


def test_the_respondent_view_has_the_field_the_browser_reads():
    assert RespondentForm.model_fields["respondent"].default == {}


# ── T2.11.14 required only when a rule holds ────────────────────────────────────

def test_the_config_takes_a_required_if_rule_and_serves_it_to_respondents():
    rule = {"==": [{"var": "q.k1"}, "Yes"]}
    stored_config = validate_question_config("text", {"required_if": rule})
    assert stored_config == {"required_if": rule}
    assert respondent_config("text", stored_config) == {"required_if": rule}
    assert validate_question_config("text", {}) is None
    # a question that is always required, a file question, and every type but display blocks
    for kind in ("single_choice", "multi_choice", "number", "file", "likert", "long_text"):
        extra = {"rows": ["a"], "columns": ["x", "y"]} if kind == "likert" else {}
        assert validate_question_config(kind, {"required_if": rule, **extra})["required_if"] == rule
    with pytest.raises(ValueError):
        validate_question_config("heading", {"required_if": rule})


def test_a_required_if_rule_is_checked_like_a_show_hide_rule():
    reads_earlier = rows({}, {"config": {"required_if": {"==": [{"var": "q.k0"}, "x"]}}})
    logic.validate_logic("questionnaire", None, reads_earlier)
    for rule, code in [
        ({"==": [{"var": "q.k1"}, "x"]}, "forms.rule_reads_later_question"),   # itself
        ({"==": [{"var": "q.k2"}, "x"]}, "forms.rule_reads_later_question"),   # a later one
        ({"==": [{"var": "hidden.nope"}, "x"]}, "forms.rule_unknown_hidden"),
        ({"var": [{"var": "x"}]}, "forms.rule_dynamic_reference"),
        ({"nope": [1]}, "forms.rule_invalid"),
    ]:
        fields = rows({}, {"config": {"required_if": rule}}, {})
        with pytest.raises(AppError) as caught:
            logic.validate_logic("questionnaire", None, fields)
        assert caught.value.code == code, rule


def test_required_if_is_saved_and_a_bad_one_is_refused(client, monkeypatch):
    from modules.forms.model import Form

    def create_form(db, *, data, fields, created_by, before_commit=None):
        form = Form(**data, created_by=created_by)
        form.id, form.is_active, form.is_archived = 70, False, False
        form.created_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        form.fields = [FormField(id=900 + i, **{k: v for k, v in f.items() if k != "id"}) for i, f in enumerate(fields)]
        return form

    monkeypatch.setattr(forms_repo, "create_form", create_form)
    monkeypatch.setattr(forms_repo, "form_has_submissions", lambda db, fid: False)
    key_a, key_b = "a" * 32, "b" * 32
    body = {"name": "S", "type": "questionnaire", "submitter_type": ["customer"], "is_active": False, "fields": [
        {"key": key_a, "question": "Happy?", "type": "boolean", "order": 0},
        {"key": key_b, "question": "Why not?", "type": "text", "order": 1,
         "config": {"required_if": {"==": [{"var": f"q.{key_a}"}, False]}}},
    ]}
    creator = employee_token(id=1, permissions=["forms:create"])
    res = client.post("/forms", headers=creator, json=body)
    assert res.status_code == 201, res.text
    assert res.json()["fields"][1]["config"]["required_if"] == {"==": [{"var": f"q.{key_a}"}, False]}
    body["fields"][0]["config"] = {"required_if": {"==": [{"var": f"q.{key_b}"}, "x"]}}
    res = client.post("/forms", headers=creator, json=body)
    assert res.status_code == 422 and res.json()["error"] == "forms.rule_reads_later_question"


def required_form(**overrides):
    """101 (A/B), and 102, which is required only when 101 is B; 103 is hidden unless 101 is B."""
    form = make_form(**{"type": "questionnaire", "published": False, "max_attempts": None,
                        "time_limit_minutes": None, **overrides})
    form.fields[1].section_id = 1
    form.fields[1].config = {"required_if": {"==": [{"var": "q.k101"}, "B"]}}
    form.sections = [form.sections[0]]
    republish(form)
    return form


@pytest.fixture
def public_required(monkeypatch):
    form = required_form()
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda d, t: form if t == "tok" else None)
    monkeypatch.setattr(subs_repo, "count_finalized_attempts", lambda d, **kw: 0)
    monkeypatch.setattr(customers_repo, "get_by_email", lambda d, **kw: None)
    return form


def test_required_when_the_rule_holds_and_not_when_it_doesnt(client, db, public_required):
    refused = submit(client, {"101": "B"})
    assert refused.status_code == 422 and refused.json()["error"] == "submissions.field_required"
    assert submit(client, {"101": "A"}).status_code == 201
    db.added.clear()
    assert submit(client, {"101": "B", "102": "because"}).status_code == 201
    assert stored(db).answers == {"101": "B", "102": "because"}


def test_a_blank_answer_does_not_satisfy_a_rule_required_question(client, public_required):
    for blank in ("", None):
        res = submit(client, {"101": "B", "102": blank})
        assert res.status_code == 422 and res.json()["error"] == "submissions.field_required"


def test_a_hidden_question_is_not_required_even_when_its_rule_holds(client, db, public_required):
    public_required.fields[1].visible_if = {"==": [{"var": "q.k101"}, "A"]}
    republish(public_required)
    # 102 is hidden when 101 is B, though required_if holds then
    assert submit(client, {"101": "B"}).status_code == 201


def test_an_always_required_question_stays_required(client, public_required):
    public_required.fields[1].is_required = True
    republish(public_required)
    assert submit(client, {"101": "A"}).status_code == 422


def test_an_exam_has_no_rule_required_questions(client, db, monkeypatch):
    form = required_form(type="exam")
    form.type = "exam"
    path = subs_service.path_of(form, {"101": "B"})
    assert path.required == set()
    assert not subs_service._required_missing(form.fields[1], {"101": "B"}, path)


def test_required_if_can_read_the_respondent(client, db, monkeypatch):
    form = required_form()
    form.fields[1].config = {"required_if": EQ_UNIT_5}
    republish(form)
    sub = attempt(form, respondent={"unit": 5})
    monkeypatch.setattr(subs_repo, "get_submission", lambda d, sid: sub)
    monkeypatch.setattr(subs_repo, "save", lambda d, s: s)
    monkeypatch.setattr(subs_repo, "count_responses", lambda d, fid: 0)
    res = client.post("/submissions/500/submit", headers=employee_token(id=2, unit_id=5), json={"answers": {"101": "A"}})
    assert res.status_code == 422 and res.json()["error"] == "submissions.field_required"
    sub2 = attempt(form, respondent={"unit": 6})
    monkeypatch.setattr(subs_repo, "get_submission", lambda d, sid: sub2)
    res = client.post("/submissions/500/submit", headers=employee_token(id=2, unit_id=6), json={"answers": {"101": "A"}})
    assert res.status_code == 200, res.text


def test_the_dry_run_lists_a_rule_required_question_as_a_problem(client, served):
    served["form"] = required_form()
    body = dry(client, answers={"k101": "B"}).json()
    assert [(p["field_id"], p["code"]) for p in body["problems"]] == [(102, "submissions.field_required")]
    assert dry(client, answers={"k101": "A"}).json()["problems"] == []
    assert dry(client, answers={"k101": "B", "k102": "x"}).json()["problems"] == []


def test_respondents_are_sent_the_rule_with_the_question(client, public_required):
    by_id = {f["id"]: f for f in client.get("/public/forms/tok").json()["fields"]}
    assert by_id[102]["config"]["required_if"] == {"==": [{"var": "q.k101"}, "B"]}
    assert by_id[102]["is_required"] is False


def test_changing_a_type_moves_the_rule_to_the_new_key():
    renamed = {"old": "new"}
    rule = {"==": [{"var": "q.old"}, "x"]}
    assert logic.rewrite_keys(rule, renamed) == {"==": [{"var": "q.new"}, "x"]}


def test_shuffling_keeps_a_rule_required_question_below_what_it_reads():
    from modules.forms import behaviour

    ruled = FormField(id=1, key="k1", question="a", type="text", order=0, section_id=1, config=None)
    reader = FormField(id=2, key="k2", question="b", type="text", order=1, section_id=1,
                       config={"required_if": {"==": [{"var": "q.k1"}, "x"]}})
    loose = FormField(id=3, key="k3", question="c", type="text", order=2, section_id=1, config=None)
    assert behaviour._rule_linked([ruled, reader, loose]) == {1, 2}


def test_form_settings_are_untouched():
    assert FormSettings().model_dump().get("required_if") is None
