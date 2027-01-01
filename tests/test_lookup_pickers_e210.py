"""E2.10, T2.10.10: country, city and branch pickers, and the organisation's
own answer lists. Their settings, the options they offer (in the reader's
language), the answers they take, the branch a response is about, the
labels results show, and lists kept to their organisation."""

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from common.errors import AppError
from common.services import places
from modules.forms import repository as forms_repo
from modules.forms import service as forms_service
from modules.forms.dto import FormFieldCreate, validate_question_config
from modules.forms.model import Form, FormField
from modules.lookup_lists import repository as lists_repo
from modules.lookup_lists.model import LookupList
from modules.submissions import service as subs_service
from modules.submissions import subject as subjects
from modules.submissions.answer_rules import validate_answer_values
from modules.units import repository as units_repo
from modules.units.model import Unit
from modules.workflow_tasks import repository as tasks_repo
from tests.conftest import employee_token, make_form, republish

STAFF = employee_token(id=1, permissions=["forms:read"])
LIST_ADMIN = employee_token(id=1, permissions=["lookup_lists:read", "lookup_lists:create", "lookup_lists:update", "lookup_lists:delete"])
OTHER_ORG = employee_token(id=1, organisation_id=99, permissions=["lookup_lists:read", "lookup_lists:update", "lookup_lists:delete"])

PRODUCTS = LookupList(id=30, organisation_id=10, name="Products", items=[
    {"code": "card", "en": "Credit card", "ar": "بطاقة ائتمان"},
    {"code": "loan", "en": "Personal loan"},
])
UNITS = {
    40: Unit(id=40, name="Maadi branch", type="branch", organisation_id=10, is_active=True),
    41: Unit(id=41, name="Head office", type="department", organisation_id=10, is_active=True),
    42: Unit(id=42, name="Rival branch", type="branch", organisation_id=99, is_active=True),
    43: Unit(id=43, name="Closed branch", type="branch", organisation_id=10, is_active=False),
}


def active_branches(db, *, organisation_id, search="", ids=None, limit=50):
    """What units_repository.active_branches asks the database for."""
    found = [u for u in UNITS.values()
             if u.organisation_id == organisation_id and u.type == "branch" and u.is_active
             and (u.id in ids if ids is not None else search.casefold() in u.name.casefold())]
    return sorted(found, key=lambda u: u.name)[:limit]


def picker(id, source, **config):
    return FormField(id=id, key=f"k{id}", question=f"Pick {source}", type="lookup", options=None,
                     config={"source": source, **config}, order=id, is_required=False, score_weight=0,
                     section_id=None, branching=None)


@pytest.fixture
def form(monkeypatch):
    form = make_form(type="questionnaire", sections=None, published=False)
    form.fields = [
        picker(1, "country"),
        picker(2, "city", country="SA"),
        picker(3, "city", country_key="k1"),
        picker(4, "branch", sets_subject=True),
        picker(5, "list", list_id=30),
    ]
    republish(form)
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form if fid == form.id else None)
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda db, t: form if t == "tok" else None)
    monkeypatch.setattr(units_repo, "get_unit", lambda db, uid: UNITS.get(uid))
    monkeypatch.setattr(units_repo, "active_branches", active_branches)
    # no versions but the current one
    monkeypatch.setattr(forms_repo, "list_versions", lambda db, fid: [])
    monkeypatch.setattr(lists_repo, "get_list", lambda db, lid: PRODUCTS if lid == 30 else None)
    return form


# ── settings ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("config", [
    {"source": "list"},
    {"source": "country", "list_id": 3},
    {"source": "branch", "country": "EG"},
    {"source": "city", "country": "EG", "country_key": "k1"},
    {"source": "country", "sets_subject": True},
    {"source": "city", "country": "egypt"},
    {"source": "planet"},
])
def test_bad_picker_settings_are_refused(config):
    with pytest.raises(ValueError):
        validate_question_config("lookup", config)


def test_the_shipped_places_are_sound():
    assert places.is_country("EG") and places.is_country("SA") and not places.is_country("XX")
    assert places.label("country", "EG", "ar") == "مصر"
    assert places.is_city("SA-riyadh", "SA") and not places.is_city("SA-riyadh", "EG")
    assert set(places.countries_with_cities()) >= {"EG", "SA", "AE", "OM", "KW", "QA", "BH", "JO"}
    # every city's country is a real one
    assert all(places.is_country(c) for c in places.countries_with_cities())


# ── the options a picker offers ────────────────────────────────────────────────

def options(client, field_id, **params):
    res = client.get(f"/forms/7/lookup-options/{field_id}", headers=STAFF, params=params)
    assert res.status_code == 200, res.text
    return [(o["code"], o["label"]) for o in res.json()]


def test_countries_and_cities_in_the_readers_language(client, form):
    assert ("EG", "Egypt") in options(client, 1, search="egy")
    arabic = client.get("/forms/7/lookup-options/1", headers={**STAFF, "Accept-Language": "ar"}, params={"search": "مص"})
    assert ("EG", "مصر") in [(o["code"], o["label"]) for o in arabic.json()]
    riyadh = options(client, 2, search="riy")
    assert riyadh == [("SA-riyadh", "Riyadh")]
    # a city picker that follows a country question gets its country from the browser
    assert all(code.startswith("AE-") for code, _ in options(client, 3, country="AE"))


def test_branches_and_lists_are_the_forms_organisations(client, form):
    assert options(client, 4) == [("40", "Maadi branch")]
    assert options(client, 5) == [("card", "Credit card"), ("loan", "Personal loan")]
    assert options(client, 5, search="بطاقة") == [("card", "Credit card")]


def test_public_respondents_get_the_same_options(client, form):
    res = client.get("/public/forms/tok/lookup-options/4")
    assert res.status_code == 200 and [o["label"] for o in res.json()] == ["Maadi branch"]
    assert client.get("/public/forms/tok/lookup-options/999").status_code == 404


def test_another_organisation_gets_no_options(client, form):
    res = client.get("/forms/7/lookup-options/4", headers=employee_token(id=1, organisation_id=99))
    assert res.status_code == 404


def test_an_answer_already_given_gets_its_label(client, form):
    """A resumed, prefilled or edited answer shows its name, not its code
    (E2.10 review)."""
    assert options(client, 4, codes=["40"]) == [("40", "Maadi branch")]
    # another organisation's branch, an inactive one, or nonsense: nothing
    assert options(client, 4, codes=["42", "43", "²", "x"]) == []
    assert options(client, 5, codes=["loan"]) == [("loan", "Personal loan")]
    assert options(client, 1, codes=["EG", "XX"]) == [("EG", "Egypt")]
    res = client.get("/public/forms/tok/lookup-options/4", params={"codes": ["40"]})
    assert [(o["code"], o["label"]) for o in res.json()] == [("40", "Maadi branch")]


def test_branch_options_are_searched_and_inactive_ones_left_out(client, form):
    assert options(client, 4, search="maadi") == [("40", "Maadi branch")]
    assert options(client, 4, search="closed") == []


def test_only_people_who_may_answer_or_read_the_form_get_its_options(client, form, monkeypatch):
    respondent = employee_token(id=5, unit_id=3)
    assert client.get("/forms/7/lookup-options/4", headers=respondent).status_code == 200
    # a form not open to employees, or to the caller's unit
    form.submitter_type = ["customer"]
    assert client.get("/forms/7/lookup-options/4", headers=respondent).status_code == 403
    form.submitter_type = ["employee"]
    form.assigned_to_units = [77]
    asked = []
    monkeypatch.setattr(tasks_repo, "is_answering", lambda db, *who: asked.append(who) or len(asked) > 1)
    assert client.get("/forms/7/lookup-options/4", headers=respondent).status_code == 403
    # unless a workflow asked them, and they are answering it (E4.1)
    assert client.get("/forms/7/lookup-options/4", headers=respondent).status_code == 200
    assert [who[:3] for who in asked] == [(7, 5, 10)] * 2  # and the time
    # its readers still may (the builder's preview)
    assert client.get("/forms/7/lookup-options/4", headers=STAFF).status_code == 200


def test_a_draft_only_question_is_not_offered_to_respondents(client, form):
    form.fields.append(picker(6, "branch"))  # added to the draft, not published
    assert client.get("/forms/7/lookup-options/6", headers=employee_token(id=5)).status_code == 404
    assert client.get("/public/forms/tok/lookup-options/6").status_code == 404
    assert client.get("/forms/7/lookup-options/6", headers=STAFF).status_code == 200


def test_lookups_have_their_own_rate_limit(client, form, monkeypatch):
    from modules.public_api import route

    buckets = []
    monkeypatch.setattr(route, "enforce", lambda key, limit, window: buckets.append(key))
    client.get("/public/forms/tok/lookup-options/1")
    assert buckets and all(k.startswith("public-lookup:") for k in buckets)


# ── answers ────────────────────────────────────────────────────────────────────

def test_country_and_city_answers_are_checked(form):
    validate_answer_values(form, {"1": "EG", "2": "SA-jeddah", "3": "AE-dubai"})
    for answers in ({"1": "XX"}, {"2": "EG-cairo"}, {"2": "nowhere"}, {"1": 5}):
        with pytest.raises(AppError):
            validate_answer_values(form, answers)


def test_branch_and_list_answers_are_checked_against_the_organisation(db, form):
    subs_service.check_lookup_answers(db, form, {"4": "40", "5": "loan"})
    # another organisation's branch, a department, an inactive branch, not an
    # id ("²" is a digit to Python), too big for one, a code the list hasn't
    for answers in ({"4": "42"}, {"4": "41"}, {"4": "43"}, {"4": "x"}, {"4": "²"}, {"4": "99999999999"},
                    {"5": "mortgage"}):
        with pytest.raises(AppError) as e:
            subs_service.check_lookup_answers(db, form, answers)
        assert e.value.status_code == 422


def test_a_city_is_one_of_the_country_picked_before_it(db, form):
    subs_service.check_lookup_answers(db, form, {"1": "AE", "3": "AE-dubai"})
    for answers in ({"1": "EG", "3": "SA-riyadh"}, {"3": "AE-dubai"}, {"1": "XX", "3": "AE-dubai"}):
        with pytest.raises(AppError) as e:
            subs_service.check_lookup_answers(db, form, answers)
        assert e.value.status_code == 422


def test_a_public_submit_with_a_unicode_digit_is_refused_not_crashed(client, form):
    form.submitter_type = ["customer"]
    res = client.post("/public/forms/tok/submit", json={
        "customer": {"first_name": "A", "last_name": "B", "email": "a@example.com"},
        "answers": {"4": "²"},
    })
    assert res.status_code == 422 and res.json()["error"] == "submissions.answer_invalid", res.text


def test_an_edit_checks_branches_and_lists_too(client, db, form, monkeypatch):
    """An edit link mustn't store another organisation's branch (E2.10 review)."""
    from modules.results import repository as results_repo
    from modules.submissions import repository as subs_repo
    from tests.conftest import make_submission

    form.settings = {"edit_window_minutes": 30}
    republish(form)
    sub = make_submission(form, status="submitted", user_id=2, answers={"4": "40"},
                          submitted_at=datetime.now(timezone.utc))
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub)
    monkeypatch.setattr(subs_repo, "lock_submission", lambda db, sid: None)
    monkeypatch.setattr(subs_repo, "save", lambda db, s: s)
    monkeypatch.setattr(results_repo, "delete_values", lambda db, sid: None)
    monkeypatch.setattr(results_repo, "unit_of_values", lambda db, sid: None)
    for bad in ("42", "43"):
        res = client.post("/submissions/500/edit", headers=employee_token(id=2), json={"answers": {"4": bad}})
        assert res.status_code == 422, res.text
    assert sub.answers == {"4": "40"}
    res = client.post("/submissions/500/edit", headers=employee_token(id=2), json={"answers": {"5": "card"}})
    assert res.status_code == 200, res.text


def test_a_branch_answer_is_the_branch_the_response_is_about(db, form):
    nobody = subjects.Subject(None, None, None)
    assert subjects.from_answers(db, form, {"4": "40"}, nobody) == subjects.Subject(None, 40, "answer")
    # a signed link (or the respondent's own pick) wins
    linked = subjects.Subject(None, 99, "link")
    assert subjects.from_answers(db, form, {"4": "40"}, linked) is linked
    # only a branch picker that says so
    # an inactive branch isn't one a response can be about
    assert subjects.from_answers(db, form, {"4": "43"}, nobody) is nobody
    form.fields[3].config = {"source": "branch"}
    assert subjects.from_answers(db, form, {"4": "40"}, nobody) is nobody


def test_answers_show_their_names(db, form):
    label = forms_service.lookup_labeller(db, 10, "ar")
    fields = {f.id: f for f in form.fields}
    assert label(fields[1], "SA") == "المملكة العربية السعودية"
    assert label(fields[2], "SA-riyadh") == "الرياض"
    assert label(fields[4], "40") == "Maadi branch"
    assert label(fields[4], "42") == "42"  # another organisation's: not named
    assert label(fields[5], "card") == "بطاقة ائتمان"
    assert label(fields[5], "loan") == "Personal loan"  # no Arabic label: the English one


def test_a_picker_can_be_saved_on_a_form():
    field = FormFieldCreate.model_validate({"question": "Which branch?", "type": "lookup", "config": {"source": "branch", "sets_subject": True}})
    assert field.config == {"source": "branch", "sets_subject": True}
    with pytest.raises(ValidationError):
        FormFieldCreate.model_validate({"question": "Q", "type": "lookup", "config": {"source": "list"}})


# ── the organisation's answer lists ────────────────────────────────────────────

@pytest.fixture
def lists(monkeypatch):
    rows = {30: PRODUCTS}

    def add(db, row):
        # what the database fills in
        row.id = 31
        row.created_at = row.updated_at = datetime(2026, 12, 9, tzinfo=timezone.utc)
        rows[31] = row
        return row

    monkeypatch.setattr(lists_repo, "get_list", lambda db, lid: rows.get(lid))
    monkeypatch.setattr(lists_repo, "list_lists", lambda db, org: [r for r in rows.values() if r.organisation_id == org])
    monkeypatch.setattr(lists_repo, "get_by_name", lambda db, org, name: next(
        (r for r in rows.values() if r.organisation_id == org and r.name.lower() == name.lower()), None))
    monkeypatch.setattr(lists_repo, "add", add)
    monkeypatch.setattr(lists_repo, "delete", lambda db, row: rows.pop(row.id))
    return rows


def test_an_admin_keeps_answer_lists(client, lists):
    res = client.post("/lookup-lists", headers=LIST_ADMIN, json={
        "name": "Regions", "items": [{"code": "north", "en": "North", "ar": "الشمال"}, {"code": "south", "en": "South"}],
    })
    assert res.status_code == 201, res.text
    assert res.json()["items"][1] == {"code": "south", "en": "South", "ar": None}
    assert [r["name"] for r in client.get("/lookup-lists", headers=LIST_ADMIN).json()] == ["Products", "Regions"]
    assert client.post("/lookup-lists", headers=LIST_ADMIN, json={"name": "products", "items": [{"code": "a", "en": "A"}]}).status_code == 409
    assert client.post("/lookup-lists", headers=LIST_ADMIN, json={"name": "Dup", "items": [{"code": "a", "en": "A"}, {"code": "a", "en": "B"}]}).status_code == 422


def test_lists_need_their_permissions(client, lists):
    assert client.get("/lookup-lists", headers=STAFF).status_code == 403
    assert client.post("/lookup-lists", headers=STAFF, json={"name": "X", "items": [{"code": "a", "en": "A"}]}).status_code == 403


def test_another_organisations_list_is_not_found(client, lists):
    assert client.get("/lookup-lists/30", headers=OTHER_ORG).status_code == 404
    assert client.patch("/lookup-lists/30", headers=OTHER_ORG, json={"name": "Mine now"}).status_code == 404
    assert client.delete("/lookup-lists/30", headers=OTHER_ORG).status_code == 404
    assert client.get("/lookup-lists", headers=OTHER_ORG).json() == []
    assert PRODUCTS.name == "Products"


def test_a_city_pickers_country_question_comes_before_it():
    def row(key, order, **config):
        return {"key": key, "order": order, "type": "lookup", "question": key, "config": config}

    forms_service._check_city_pickers(None, [row("c", 0, source="country"), row("t", 1, source="city", country_key="c")])
    for fields in (
        [row("t", 0, source="city", country_key="c"), row("c", 1, source="country")],  # after it
        [row("t", 0, source="city", country_key="nowhere")],
        [row("b", 0, source="branch"), row("t", 1, source="city", country_key="b")],  # not a country question
    ):
        with pytest.raises(AppError) as e:
            forms_service._check_city_pickers(None, fields)
        assert e.value.code == "forms.lookup_country_key"


def test_a_list_forms_use_isnt_deleted(client, lists, monkeypatch):
    """Its questions would offer nothing (E2.10 review)."""
    asked = []
    monkeypatch.setattr(lists_repo, "forms_using",
                        lambda db, org, lid: asked.append((org, lid)) or ["Branch survey"])
    res = client.delete("/lookup-lists/30", headers=LIST_ADMIN)
    assert res.status_code == 409 and res.json()["error"] == "lookup_lists.in_use"
    assert "Branch survey" in res.text and asked == [(10, 30)] and 30 in lists
    monkeypatch.setattr(lists_repo, "forms_using", lambda db, org, lid: [])
    assert client.delete("/lookup-lists/30", headers=LIST_ADMIN).status_code == 204
    assert 30 not in lists


def test_a_list_change_logs_codes_not_the_whole_list(client, db, lists, monkeypatch):
    from modules.audit.model import AuditEvent

    # PRODUCTS is shared: put it back after
    monkeypatch.setattr(PRODUCTS, "items", list(PRODUCTS.items))
    at = datetime(2026, 12, 9, tzinfo=timezone.utc)
    monkeypatch.setattr(PRODUCTS, "created_at", at, raising=False)
    monkeypatch.setattr(PRODUCTS, "updated_at", at, raising=False)
    res = client.patch("/lookup-lists/30", headers=LIST_ADMIN, json={"items": [
        {"code": "card", "en": "Card"}, {"code": "auto", "en": "Car loan"},
    ]})
    assert res.status_code == 200, res.text
    (entry,) = [o for o in db.added if isinstance(o, AuditEvent)]
    assert entry.changes == {"items": {"added": ["auto"], "removed": ["loan"]}}
    assert entry.data == {"items": 2, "relabelled": ["card"]}


def test_the_same_name_at_the_same_moment_is_a_409(client, lists, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    def clash(db, row):
        raise IntegrityError("insert", {}, Exception("duplicate key"))

    monkeypatch.setattr(lists_repo, "add", clash)
    res = client.post("/lookup-lists", headers=LIST_ADMIN, json={"name": "Regions", "items": [{"code": "a", "en": "A"}]})
    assert res.status_code == 409 and res.json()["error"] == "lookup_lists.name_taken"
