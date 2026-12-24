"""E0.2 T0.2.3: organisations, tenants and the permission catalogue are gated
by the platform-admin flag, never by a role permission."""

from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import IntegrityError

from modules.auth import repository as auth_repo
from modules.auth.service import _build_employee_claims
from modules.organisations import repository as orgs_repo
from modules.organisations.model import Organisation
from modules.roles import repository as roles_repo
from modules.tenants import repository as tenants_repo
from tests.conftest import employee_token

# Everything an organisation role could ever have held, including the old
# platform permissions. None of it may open a platform endpoint.
EVERY_ROLE_PERMISSION = [
    f"{r}:{a}"
    for r in ["organisations", "tenants", "roles"]
    for a in ["read", "create", "update", "delete"]
]

ORGS = {
    10: Organisation(id=10, name="Acme", subscription_end=date(2027, 1, 1), subscription_plan_id=1),
    20: Organisation(id=20, name="Other", subscription_end=None, subscription_plan_id=1),
}


def org_admin(**kw):
    return employee_token(organisation_id=10, is_admin=True, permissions=EVERY_ROLE_PERMISSION, **kw)


def member():
    return employee_token(organisation_id=10)


def platform():
    return employee_token(organisation_id=10, is_platform_admin=True)


@pytest.fixture
def orgs(monkeypatch):
    ORGS[10].name = "Acme"
    monkeypatch.setattr(orgs_repo, "get_organisation", lambda db, oid: ORGS.get(oid))
    monkeypatch.setattr(orgs_repo, "list_organisations", lambda db, limit, offset: list(ORGS.values()))
    monkeypatch.setattr(orgs_repo, "count_organisations", lambda db: len(ORGS))
    monkeypatch.setattr(orgs_repo, "get_organisation_by_external_id", lambda db, x: None)
    return ORGS


# ── organisations ────────────────────────────────────────────────────────────

def test_platform_admin_lists_every_organisation(client, orgs):
    res = client.get("/organisations", headers=platform())
    assert res.status_code == 200
    assert [o["id"] for o in res.json()["items"]] == [10, 20]


@pytest.mark.parametrize("who", [org_admin, member])
def test_everyone_else_lists_only_their_own_organisation(client, orgs, who):
    res = client.get("/organisations", headers=who())
    assert res.status_code == 200
    body = res.json()
    assert [o["id"] for o in body["items"]] == [10]
    assert body["total"] == 1


@pytest.mark.parametrize("who", [org_admin, member])
def test_other_organisation_is_not_found(client, orgs, who):
    assert client.get("/organisations/10", headers=who()).status_code == 200
    assert client.get("/organisations/20", headers=who()).status_code == 404


def test_platform_admin_reads_any_organisation(client, orgs):
    assert client.get("/organisations/20", headers=platform()).status_code == 200


@pytest.mark.parametrize("who", [org_admin, member])
def test_only_platform_admin_creates_or_deletes_organisations(client, orgs, db, who):
    assert client.post("/organisations", json={"name": "New"}, headers=who()).status_code == 403
    assert client.delete("/organisations/10", headers=who()).status_code == 403
    assert db.commits == 0 and db.deleted == []


EMPTY = {"employees": 0, "units": 0, "customers": 0, "forms": 0, "tenants": 0, "data_tables": 0}


@pytest.fixture
def deleting(monkeypatch):
    from modules.files import service as files

    seen = SimpleNamespace(contents=dict(EMPTY), locked=[], counted=[], stored_deleted=[])
    monkeypatch.setattr(orgs_repo, "lock_organisation", lambda db, oid: seen.locked.append(oid))
    monkeypatch.setattr(orgs_repo, "contents", lambda db, oid: seen.counted.append(oid) or seen.contents)
    monkeypatch.setattr(files.repository, "files_of_organisations", lambda db, ids: [])
    monkeypatch.setattr(files, "delete_stored_objects", seen.stored_deleted.append)
    return seen


def test_platform_admin_deletes_an_empty_organisation(client, orgs, db, deleting):
    assert client.delete("/organisations/20", headers=platform()).status_code == 204
    assert db.deleted == [ORGS[20]]
    assert deleting.locked == deleting.counted == [20]


@pytest.mark.parametrize("kind", list(EMPTY))
def test_an_organisation_that_is_not_empty_is_refused_with_the_reason(client, orgs, db, deleting, kind):
    deleting.contents[kind] = 3
    res = client.delete("/organisations/20", headers=platform())
    assert res.status_code == 409 and res.json()["error"] == "organisations.not_empty"
    assert f"{kind.replace('_', ' ')}: 3" in res.json()["detail"].lower()
    assert db.deleted == [] and db.commits == 0 and db.added == []
    assert deleting.stored_deleted == []


def test_the_reason_is_in_the_callers_language(client, orgs, deleting):
    deleting.contents["units"] = 2
    res = client.delete("/organisations/20", headers={**platform(), "Accept-Language": "ar"})
    assert res.status_code == 409 and "الوحدات: 2" in res.json()["detail"]


def test_a_delete_the_database_refuses_keeps_the_files(client, orgs, db, deleting, monkeypatch):
    def refuse():
        raise IntegrityError("delete", {}, Exception("still referenced"))

    monkeypatch.setattr(db, "commit", refuse)
    res = client.delete("/organisations/20", headers=platform())
    assert res.status_code == 409 and res.json()["error"] == "organisations.in_use"
    assert db.rollbacks == 1 and deleting.stored_deleted == []


def test_org_admin_edits_own_organisation(client, orgs, db):
    res = client.patch("/organisations/10", json={"name": "Acme Ltd"}, headers=org_admin())
    assert res.status_code == 200
    assert ORGS[10].name == "Acme Ltd"


def test_org_admin_cannot_edit_another_organisation(client, orgs, db):
    res = client.patch("/organisations/20", json={"name": "Hijacked"}, headers=org_admin())
    assert res.status_code == 404
    assert ORGS[20].name == "Other"


def test_member_cannot_edit_own_organisation(client, orgs, db):
    res = client.patch("/organisations/10", json={"name": "Nope"}, headers=member())
    assert res.status_code == 403
    assert db.commits == 0


@pytest.mark.parametrize(
    "change",
    [{"subscription_plan_id": 2}, {"subscription_end": "2030-01-01"}, {"external_id": "x-1"}],
)
def test_org_admin_cannot_change_billing_fields(client, orgs, db, change):
    res = client.patch("/organisations/10", json=change, headers=org_admin())
    assert res.status_code == 403
    assert db.commits == 0


def test_org_admin_form_echoing_billing_fields_still_saves(client, orgs, db):
    # the frontend edit form sends subscription_end back unchanged
    res = client.patch(
        "/organisations/10",
        json={"name": "Acme Two", "subscription_end": "2027-01-01"},
        headers=org_admin(),
    )
    assert res.status_code == 200
    assert ORGS[10].name == "Acme Two"


def test_platform_admin_changes_billing_fields(client, orgs, db, monkeypatch):
    from modules.subscriptions import repository as subscriptions_repository

    monkeypatch.setattr(subscriptions_repository, "get_plan", lambda db, plan_id: object())
    res = client.patch("/organisations/20", json={"subscription_plan_id": 2}, headers=platform())
    assert res.status_code == 200
    assert ORGS[20].subscription_plan_id == 2
    ORGS[20].subscription_plan_id = 1


# ── tenants ──────────────────────────────────────────────────────────────────

def test_tenants_are_not_mounted(client):
    assert client.get("/tenants", headers=platform()).status_code == 404


def test_parked_tenants_router_still_needs_platform_admin(db, monkeypatch):
    """Unmounted with Mentions (E0.3), but if it's ever mounted again it must
    still refuse organisation admins."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from db import get_db
    from modules.tenants.route import router as tenants_router

    app = FastAPI()
    app.include_router(tenants_router)
    app.dependency_overrides[get_db] = lambda: db
    parked = TestClient(app)
    monkeypatch.setattr(tenants_repo, "list_tenants", lambda db, **kw: [], raising=False)
    monkeypatch.setattr(tenants_repo, "count_tenants", lambda db, **kw: 0, raising=False)
    assert parked.get("/tenants", headers=org_admin()).status_code == 403
    assert parked.post("/tenants", json={"name": "t", "email": "t@x.com"}, headers=org_admin()).status_code == 403
    assert parked.get("/tenants", headers=platform()).status_code == 200


# ── permission catalogue ─────────────────────────────────────────────────────

def test_org_admin_can_read_the_catalogue(client, monkeypatch):
    monkeypatch.setattr(roles_repo, "list_permissions", lambda db: [])
    assert client.get("/roles/permissions", headers=org_admin()).status_code == 200


def test_only_platform_admin_seeds_the_catalogue(client, db):
    res = client.post("/roles/permissions/seed", headers=org_admin())
    assert res.status_code == 403
    assert db.commits == 0


@pytest.mark.parametrize(
    "method, path, body",
    [
        ("post", "/roles/permissions", {"resource": "x", "action": "read"}),
        ("delete", "/roles/permissions/1", None),
    ],
)
@pytest.mark.parametrize("who", ["org_admin", "platform"])
def test_the_catalogue_is_read_only_for_everyone(client, db, method, path, body, who):
    # endpoints check names written in the code, so adding or deleting a
    # permission through the API is switched off, for platform admins too
    headers = org_admin() if who == "org_admin" else platform()
    kwargs = {"json": body} if body is not None else {}
    res = client.request(method.upper(), path, headers=headers, **kwargs)
    assert res.status_code in (404, 405, 422)
    assert db.commits == 0


# ── the flag travels in the token ────────────────────────────────────────────

@pytest.mark.parametrize("flag", [True, False])
def test_token_claims_carry_the_platform_admin_flag(monkeypatch, flag):
    monkeypatch.setattr(auth_repo, "get_role_claims", lambda db, rid: ("admin", True, []))
    employee = SimpleNamespace(
        id=1, organisation_id=10, role_id=3, unit_id=None, is_platform_admin=flag
    )
    claims = _build_employee_claims(None, employee)
    assert claims["is_platform_admin"] is flag
    assert claims["is_admin"] is True  # org admin is unrelated to the flag
