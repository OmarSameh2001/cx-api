"""E2.5: the customers screen (T2.5.4) and forms assigned to customers with
personal links (T2.5.7). Every route stays inside the caller's organisation:
another organisation's customer, form or assignment is missing (404)."""

from datetime import datetime, timezone

import pytest

from modules.customer_assignments import repository as assignments_repo
from modules.customer_assignments.model import FormCustomerAssignment
from modules.customers import repository as customers_repo
from modules.customers.model import Customer
from modules.forms import behaviour
from modules.forms import repository as forms_repo
from modules.submissions import repository as subs_repo
from modules.submissions.model import Submission
from tests.conftest import employee_token, make_form

ADMIN = employee_token(id=1, organisation_id=10, is_admin=True,
                       permissions=["customers:read", "customers:create", "customers:update", "customers:delete"])
OTHER_ORG = employee_token(id=80, organisation_id=20, is_admin=True,
                           permissions=["customers:read", "customers:create", "customers:update", "customers:delete"])

ANN = Customer(id=5, organisation_id=10, first_name="Ann", last_name="Lee", email="ann@acme.io", phone=None)


@pytest.fixture(autouse=True)
def customers(monkeypatch):
    rows = {5: ANN}
    monkeypatch.setattr(customers_repo, "get", lambda db, i: rows.get(i))
    monkeypatch.setattr(customers_repo, "response_stats", lambda db, ids: {})
    return rows


# ── customers ───────────────────────────────────────────────────────────────

def test_the_list_is_the_callers_organisations(client, monkeypatch):
    seen = {}
    monkeypatch.setattr(customers_repo, "list_customers", lambda db, **kw: seen.update(kw) or [ANN])
    monkeypatch.setattr(customers_repo, "count_customers", lambda db, **kw: 1)
    res = client.get("/customers?search=ann", headers=OTHER_ORG)
    assert res.status_code == 200 and seen["organisation_id"] == 20 and seen["search"] == "ann"


@pytest.mark.parametrize("method, path, body", [
    ("GET", "/customers/5", None),
    ("PATCH", "/customers/5", {"first_name": "X"}),
    ("DELETE", "/customers/5", None),
    ("GET", "/customers/5/responses", None),
    ("GET", "/customers/5/form-assignments", None),
])
def test_another_organisations_customer_is_missing(client, db, method, path, body):
    res = client.request(method, path, headers=OTHER_ORG, json=body)
    assert res.status_code == 404 and res.json()["error"] == "customers.not_found"
    assert db.commits == 0 and db.deleted == []


def test_an_email_is_unique_within_the_organisation(client, monkeypatch):
    monkeypatch.setattr(customers_repo, "get_by_email", lambda db, **kw: ANN if kw["organisation_id"] == 10 else None)
    monkeypatch.setattr(customers_repo, "get_by_external_id", lambda db, **kw: None)
    body = {"first_name": "A", "last_name": "B", "email": "ANN@acme.io"}
    res = client.post("/customers", headers=ADMIN, json=body)
    assert res.status_code == 409 and res.json()["error"] == "customers.email_in_use"


def test_changes_to_a_customer_are_audited_without_their_values(client, db, monkeypatch):
    monkeypatch.setattr(customers_repo, "get_by_email", lambda db, **kw: None)
    res = client.patch("/customers/5", headers=ADMIN, json={"phone": "+201000"})
    assert res.status_code == 200, res.text
    (entry,) = [o for o in db.added if type(o).__name__ == "AuditEvent"]
    assert entry.action == "customer.updated" and "+201000" not in str(entry.changes)
    ANN.phone = None


def test_non_reviewers_see_only_responses_to_their_own_forms(client, monkeypatch):
    seen = {}
    monkeypatch.setattr(subs_repo, "list_submissions", lambda db, **kw: seen.update(kw) or [])
    monkeypatch.setattr(subs_repo, "count_submissions", lambda db, **kw: 0)
    agent = employee_token(id=33, organisation_id=10, permissions=["customers:read"])
    assert client.get("/customers/5/responses", headers=agent).status_code == 200
    assert seen["form_created_by"] == 33 and seen["organisation_id"] == 10 and seen["customer_id"] == 5
    reviewer = employee_token(id=34, organisation_id=10, permissions=["customers:read", "submissions:read"])
    client.get("/customers/5/responses", headers=reviewer)
    assert seen["form_created_by"] is None


# ── assignments ─────────────────────────────────────────────────────────────

@pytest.fixture
def form(monkeypatch):
    holder = {"form": make_form(type="questionnaire", max_attempts=None, time_limit_minutes=None)}
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: holder["form"] if fid == 7 else None)
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda db, t: holder["form"] if t == "tok" else None)
    monkeypatch.setattr(customers_repo, "ids_in_organisation",
                        lambda db, *, organisation_id, customer_ids: {5} if organisation_id == 10 else set())
    return holder


@pytest.fixture
def stored(monkeypatch, form):
    rows: dict[int, FormCustomerAssignment] = {}

    def add(db, new):
        for a in new:
            a.id = 300 + len(rows)
            a.assigned_at = datetime(2026, 11, 1, tzinfo=timezone.utc)
            a.customer, a.form = ANN, form["form"]
            rows[a.id] = a

    def for_form(db, *, form_id, customer_ids):
        return {a.customer_id: a for a in rows.values() if a.form_id == form_id and a.customer_id in customer_ids}

    monkeypatch.setattr(assignments_repo, "add", add)
    monkeypatch.setattr(assignments_repo, "for_form_and_customers", for_form)
    monkeypatch.setattr(assignments_repo, "get", lambda db, i: rows.get(i))
    monkeypatch.setattr(assignments_repo, "find",
                        lambda db, *, form_id, customer_id: next(
                            (a for a in rows.values() if a.form_id == form_id and a.customer_id == customer_id), None))
    import modules.customer_assignments.service as service

    monkeypatch.setattr(service, "_finished_responses", lambda db, form_id, ids: {})
    return rows


def assign(client, body=None, headers=ADMIN):
    return client.post("/forms/7/customer-assignments", headers=headers, json=body or {"customer_ids": [5]})


def test_assigning_gives_each_customer_a_personal_link(client, db, form, stored):
    res = assign(client)
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["created"] == 1 and body["items"][0]["status"] == "pending"
    token = body["items"][0]["invite_token"]
    assert behaviour.read_invite(7, token) == (300, 5)
    assert behaviour.read_invite(8, token) is None  # another form's link
    assert assign(client).json() == {**assign(client).json(), "created": 0, "already_assigned": 1}


@pytest.mark.parametrize("change, code", [
    ({"settings": {"anonymous": True}}, "customer_assignments.anonymous_form"),
    ({"public_token": None}, "customer_assignments.no_public_link"),
    ({"submitter_type": ["employee"]}, "customer_assignments.not_for_customers"),
])
def test_only_named_public_questionnaires_can_be_assigned(client, form, stored, change, code):
    for k, v in change.items():
        setattr(form["form"], k, v)
    res = assign(client)
    assert res.status_code == 409 and res.json()["error"] == code


def test_another_organisations_customers_or_forms_cant_be_assigned(client, form, stored):
    res = assign(client, {"customer_ids": [5, 6]})
    assert res.status_code == 404 and res.json()["error"] == "customers.id_not_found"
    assert assign(client, headers=OTHER_ORG).status_code == 404
    assert stored == {}


def test_assigning_needs_the_right_to_manage_the_form(client, form, stored):
    agent = employee_token(id=33, organisation_id=10, permissions=["customers:read", "forms:read"])
    res = assign(client, headers=agent)
    assert res.status_code == 403 and res.json()["error"] == "forms.manage_denied"


def test_a_personal_link_answers_without_typing_details(client, db, form, stored, monkeypatch):
    monkeypatch.setattr(subs_repo, "count_finalized_attempts", lambda db, **kw: 0)
    form["form"].scoring = {"enabled": True}
    token = assign(client).json()["items"][0]["invite_token"]
    shown = client.get(f"/public/forms/tok?invite={token}").json()
    assert shown["invite"] == {"first_name": "Ann", "answered": False, "can_answer": True}
    res = client.post("/public/forms/tok/submit", json={"answers": {"101": "A"}, "invite": token})
    assert res.status_code == 201, res.text
    (sub,) = [o for o in db.added if isinstance(o, Submission)]
    assert sub.customer_id == 5 and sub.contact["email"] == "ann@acme.io"
    assert stored[300].submission_id == sub.id and stored[300].answered_at is not None


def test_a_removed_assignment_ends_its_link(client, db, form, stored, monkeypatch):
    token = assign(client).json()["items"][0]["invite_token"]
    assert client.delete("/forms/7/customer-assignments/300", headers=OTHER_ORG).status_code == 404
    assert client.delete("/forms/7/customer-assignments/300", headers=ADMIN).status_code == 204
    stored.clear()
    res = client.post("/public/forms/tok/submit", json={"answers": {"101": "A"}, "invite": token})
    assert res.status_code == 422 and res.json()["error"] == "public_forms.invite_invalid"


def test_a_forged_link_is_refused(client, form, stored):
    forged = behaviour.invite_token(7, 5, 300)[:-2] + "xx"
    res = client.get(f"/public/forms/tok?invite={forged}")
    assert res.status_code == 422 and res.json()["error"] == "public_forms.invite_invalid"


@pytest.mark.parametrize("model, relation", [
    ("modules.customers.model.Customer", "submissions"),
    ("modules.units.model.Unit", "employees"),
    ("modules.units.model.Unit", "child_units"),
    ("modules.employees.model.Employee", "submissions"),
    ("modules.organisations.model.Organisation", "employees"),
    ("modules.organisations.model.Organisation", "units"),
    ("modules.organisations.model.Organisation", "tenant"),
])
def test_deletes_are_refused_by_the_database_not_done_by_detaching(model, relation):
    # Without this the ORM clears the children's foreign key first, so
    # deleting a customer with responses (or a unit with employees) quietly
    # cuts them loose instead of being refused as in use (409).
    import importlib

    from sqlalchemy import inspect

    module, name = model.rsplit(".", 1)
    mapper = inspect(getattr(importlib.import_module(module), name))
    assert mapper.relationships[relation].passive_deletes == "all"
