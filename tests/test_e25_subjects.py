"""E2.5: the employee and branch a response is about (T2.5.1), branches and
unit heads (T2.5.2), and managers with their reporting lines (T2.5.3).
Everything stays inside the form's (or the caller's) organisation."""

import pytest

from modules.customers import repository as customers_repo
from modules.employees import repository as employees_repo
from modules.employees.model import Employee
from modules.forms import behaviour
from modules.forms import repository as forms_repo
from modules.results import repository as results_repo
from modules.results.model import SubmissionValue
from modules.submissions import repository as subs_repo
from modules.submissions import service as subs_service
from modules.submissions import subject as subjects
from modules.submissions.model import Submission
from modules.units import repository as units_repo
from modules.units.model import Unit
from tests.conftest import employee_token, make_form, make_submission

DETAILS = {"email": "ann@acme.io", "first_name": "Ann", "last_name": "Lee"}

# org 10: employee 12 in branch 3, employee 13 inactive; org 20: employee 90, unit 9
PEOPLE = {
    12: Employee(id=12, organisation_id=10, first_name="Sara", last_name="Ali", unit_id=3, is_active=True),
    13: Employee(id=13, organisation_id=10, first_name="Old", last_name="Timer", unit_id=3, is_active=False),
    90: Employee(id=90, organisation_id=20, first_name="Other", last_name="Org", unit_id=9, is_active=True),
}
UNITS = {
    3: Unit(id=3, organisation_id=10, name="Maadi branch", type="branch", is_active=True),
    4: Unit(id=4, organisation_id=10, name="Closed branch", type="branch", is_active=False),
    9: Unit(id=9, organisation_id=20, name="Their branch", type="branch", is_active=True),
}


@pytest.fixture(autouse=True)
def org_data(monkeypatch):
    monkeypatch.setattr(employees_repo, "get_employee", lambda db, i: PEOPLE.get(i))
    monkeypatch.setattr(units_repo, "get_unit", lambda db, i: UNITS.get(i))


def questionnaire(subject=None, **settings):
    form = make_form(type="questionnaire", max_attempts=None, time_limit_minutes=None, scoring={"enabled": True})
    form.settings = {**(form.settings or {}), **settings, **({"subject": subject} if subject else {})}
    return form


# ── rules ───────────────────────────────────────────────────────────────────

def test_a_pick_is_only_what_the_form_asks_for(db):
    form = questionnaire({"employee": "optional"})
    with pytest.raises(Exception) as err:
        subjects.picked(db, form, employee_id=None, unit_id=3)
    assert err.value.code == "submissions.subject_not_asked"


@pytest.mark.parametrize("employee_id, unit_id", [(90, None), (None, 9), (13, None), (None, 4), (404, None)])
def test_a_pick_must_be_an_active_one_of_the_forms_organisation(db, employee_id, unit_id):
    form = questionnaire({"employee": "optional", "unit": "optional"})
    with pytest.raises(Exception) as err:
        subjects.picked(db, form, employee_id=employee_id, unit_id=unit_id)
    assert err.value.status_code == 404 and err.value.code == "submissions.subject_not_found"


def test_picking_an_employee_gives_their_branch(db):
    form = questionnaire({"employee": "required"})
    about = subjects.picked(db, form, employee_id=12, unit_id=None)
    assert (about.employee_id, about.unit_id, about.source) == (12, 3, "picked")


def test_a_link_from_another_organisation_names_nobody(db):
    form = questionnaire()
    prefill = behaviour.Prefill(subject_employee_id=90, subject_unit_id=9)
    assert subjects.from_link(db, form, prefill).empty


def test_the_signed_link_carries_the_subject():
    form = questionnaire()
    token = behaviour.prefill_token(form.id, hidden={}, answers={}, expires_at=None,
                                    subject_employee_id=12, subject_unit_id=3)
    read = behaviour.read_prefill(form, token, code="x")
    assert (read.subject_employee_id, read.subject_unit_id) == (12, 3)


def test_answers_count_under_the_branch_they_are_about(db, monkeypatch):
    """The order of results.repository._counted_unit: the branch, the rows'
    unit, then the respondent's own."""
    stored = {500: 5}
    monkeypatch.setattr(results_repo, "unit_of_values", lambda db, sid: stored.get(sid))
    form = questionnaire()
    sub = make_submission(form, status="submitted", subject_unit_id=3)
    sub.employee = Employee(id=2, organisation_id=10, first_name="R", last_name="S", unit_id=7)
    assert subs_service.counted_unit(db, sub) == 3
    sub.subject_unit_id = None
    assert subs_service.counted_unit(db, sub) == 5  # answered in 5, in 7 now
    stored.clear()  # not graded yet
    assert subs_service.counted_unit(db, sub) == 7
    sub.employee = None  # an anonymous or public one
    assert subs_service.counted_unit(db, sub) is None


# ── prefilled links ─────────────────────────────────────────────────────────

def prefill_link(client, body, *, org=10):
    return client.post("/forms/7/prefill-links", headers=employee_token(id=1, organisation_id=org, is_admin=True),
                       json=body)


@pytest.fixture
def form7(monkeypatch):
    holder = {"form": questionnaire()}
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: holder["form"] if fid == 7 else None)
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda db, t: holder["form"] if t == "tok" else None)
    monkeypatch.setattr(subs_repo, "count_finalized_attempts", lambda db, **kw: 0)
    monkeypatch.setattr(customers_repo, "get_by_email", lambda db, **kw: None)
    return holder


@pytest.mark.parametrize("body, code", [
    ({"subject_employee_id": 90}, "forms.subject_employee_not_found"),
    ({"subject_unit_id": 9}, "forms.subject_unit_not_found"),
])
def test_a_link_cant_name_another_organisations_people_or_branches(client, form7, body, code):
    res = prefill_link(client, body)
    assert res.status_code == 404 and res.json()["error"] == code


def test_a_public_response_from_a_branch_link_is_about_that_branch(client, db, form7):
    token = prefill_link(client, {"subject_employee_id": 12}).json()["token"]
    shown = client.get(f"/public/forms/tok?prefill={token}").json()
    assert shown["subject"] == {"employee_name": "Sara Ali", "unit_name": "Maadi branch"}
    res = client.post("/public/forms/tok/submit", json={"customer": DETAILS, "answers": {"101": "A"}, "prefill": token})
    assert res.status_code == 201, res.text
    (sub,) = [o for o in db.added if isinstance(o, Submission)]
    assert (sub.subject_employee_id, sub.subject_unit_id, sub.subject_source) == (12, 3, "link")
    rows = [o for o in db.added if isinstance(o, SubmissionValue)]
    assert rows and all(r.unit_id == 3 and r.subject_employee_id == 12 for r in rows)
    events = [o for o in db.added if type(o).__name__ == "OutboxEvent"]
    assert events[0].payload["subject_employee_id"] == 12 and events[0].payload["subject_unit_id"] == 3


def test_a_form_that_needs_a_branch_refuses_a_public_response_without_one(client, db, form7):
    form7["form"] = questionnaire({"unit": "required"})
    assert client.get("/public/forms/tok").json()["subject_missing"] is True
    res = client.post("/public/forms/tok/submit", json={"customer": DETAILS, "answers": {"101": "A"}})
    assert res.status_code == 422 and res.json()["error"] == "public_forms.subject_required"
    assert db.commits == 0


# ── signed-in respondents pick ──────────────────────────────────────────────

@pytest.fixture
def started(monkeypatch, form7):
    holder = {}
    monkeypatch.setattr(subs_repo, "find_open_submission", lambda db, **kw: None)

    def create(db, **kw):
        holder.update(kw)
        sub = make_submission(form7["form"], subject_employee_id=kw.get("subject_employee_id"),
                              subject_unit_id=kw.get("subject_unit_id"), subject_source=kw.get("subject_source"))
        # as the database's refresh would load them
        sub.subject_employee = PEOPLE.get(kw.get("subject_employee_id"))
        sub.subject_unit = UNITS.get(kw.get("subject_unit_id"))
        return sub

    monkeypatch.setattr(subs_repo, "create_submission", create)
    return holder


def test_an_employee_picks_who_the_response_is_about(client, form7, started):
    form7["form"] = questionnaire({"employee": "required"})
    res = client.post("/submissions/start", headers=employee_token(id=2),
                      json={"form_id": 7, "subject_employee_id": 12})
    assert res.status_code == 201, res.text
    assert (started["subject_employee_id"], started["subject_unit_id"], started["subject_source"]) == (12, 3, "picked")
    assert res.json()["subject_employee_name"] == "Sara Ali"


def test_an_employee_cant_pick_another_organisations_employee(client, form7, started):
    form7["form"] = questionnaire({"employee": "optional"})
    res = client.post("/submissions/start", headers=employee_token(id=2),
                      json={"form_id": 7, "subject_employee_id": 90})
    assert res.status_code == 404 and res.json()["error"] == "submissions.subject_not_found"


def test_a_required_subject_is_needed_to_submit(client, monkeypatch, form7):
    form7["form"] = form = questionnaire({"unit": "required"})
    sub = make_submission(form, answers={"101": "A"})
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub)
    res = client.post("/submissions/500/submit", headers=employee_token(id=2), json={})
    assert res.status_code == 422 and res.json()["error"] == "submissions.subject_required"


def test_a_subject_set_by_a_link_cant_be_changed(client, monkeypatch, form7):
    form7["form"] = form = questionnaire({"employee": "optional"})
    sub = make_submission(form, subject_employee_id=12, subject_unit_id=3, subject_source="link")
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub)
    res = client.patch("/submissions/500/draft", headers=employee_token(id=2),
                       json={"answers": {}, "subject": {"employee_id": None}})
    assert res.status_code == 409 and res.json()["error"] == "submissions.subject_locked"


def test_subject_options_are_the_forms_organisations_only(client, monkeypatch, form7):
    form7["form"] = form = questionnaire({"employee": "optional"})
    sub = make_submission(form)
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub)
    seen = {}
    import modules.shared.lookup.employee_lookup as lookup

    monkeypatch.setattr(lookup, "search_employees", lambda db, **kw: seen.update(kw) or [])
    res = client.get("/submissions/500/subject-options?kind=employee", headers=employee_token(id=2))
    assert res.status_code == 200 and seen["organisation_id"] == 10
    res = client.get("/submissions/500/subject-options?kind=unit", headers=employee_token(id=2))
    assert res.status_code == 422  # the form doesn't ask for a branch
    res = client.get("/submissions/500/subject-options?kind=employee", headers=employee_token(id=3))
    assert res.status_code in (403, 404)  # not their response


# ── units: branches and heads ───────────────────────────────────────────────

def test_unit_types_are_a_fixed_list(client):
    res = client.post("/units", headers=employee_token(is_admin=True, permissions=["units:create"]),
                      json={"name": "X", "organisation_id": 10, "type": "shop"})
    assert res.status_code == 422


def test_a_unit_head_from_another_organisation_is_refused(client, monkeypatch):
    monkeypatch.setattr(units_repo, "get_unit_by_external_id", lambda db, x, org: None)
    res = client.post("/units", headers=employee_token(is_admin=True, permissions=["units:create"]),
                      json={"name": "Branch", "organisation_id": 10, "type": "branch", "head_employee_id": 90})
    assert res.status_code == 404 and res.json()["error"] == "units.head_not_found"


def test_unit_external_ids_are_checked_inside_the_organisation(client, monkeypatch):
    seen = []
    monkeypatch.setattr(units_repo, "get_unit_by_external_id", lambda db, x, org: seen.append(org))
    def create(db, **kw):
        unit = Unit(id=50, **kw)
        monkeypatch.setitem(UNITS, 50, unit)
        return unit

    monkeypatch.setattr(units_repo, "create_unit", create)
    client.post("/units", headers=employee_token(is_admin=True, permissions=["units:create"]),
                json={"name": "Branch", "organisation_id": 10, "external_id": "B-1"})
    assert seen == [10]


# ── managers ────────────────────────────────────────────────────────────────

def edit_manager(client, employee_id, manager_id):
    return client.patch(f"/employees/{employee_id}", json={"manager_id": manager_id},
                        headers=employee_token(id=1, is_admin=True, permissions=["employees:update"],
                                               assigned_unit_ids=[3]))


def test_an_employee_cant_manage_themselves(client):
    res = edit_manager(client, 12, 12)
    assert res.status_code == 400 and res.json()["error"] == "employees.own_manager"


def test_reporting_lines_cant_loop(client, monkeypatch):
    PEOPLE[14] = Employee(id=14, organisation_id=10, first_name="Boss", last_name="B", unit_id=3, is_active=True)
    try:
        # 14 already reports to 12 (via 15): making 14 manage 12 would loop
        monkeypatch.setattr(employees_repo, "management_chain_ids", lambda db, eid, org: [15, 12] if eid == 14 else [])
        res = edit_manager(client, 12, 14)
        assert res.status_code == 400 and res.json()["error"] == "employees.manager_loop"
    finally:
        PEOPLE.pop(14)


def test_a_manager_from_another_organisation_is_missing(client):
    res = edit_manager(client, 12, 90)
    assert res.status_code == 404 and res.json()["error"] == "employees.manager_not_found"


def test_the_chain_of_another_organisations_employee_is_missing(client):
    res = client.get("/employees/90/chain", headers=employee_token(is_admin=True, permissions=["employees:read"],
                                                                    assigned_unit_ids=[3]))
    assert res.status_code == 404


def test_the_chain_stays_in_the_organisation(client, monkeypatch):
    seen = {}
    monkeypatch.setattr(employees_repo, "management_chain_ids",
                        lambda db, eid, org: seen.update(org=org) or [14])
    monkeypatch.setattr(employees_repo, "get_employees_in_organisation",
                        lambda db, ids, org: [Employee(id=14, first_name="B", last_name="B", is_active=True,
                                                       unit_id=None, organisation_id=org)])
    res = client.get("/employees/12/chain", headers=employee_token(permissions=["employees:read"], assigned_unit_ids=[3]))
    assert res.status_code == 200 and seen["org"] == 10 and [e["id"] for e in res.json()] == [14]
