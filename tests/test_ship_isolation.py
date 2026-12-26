"""Ship-readiness review (11 Dec 2026): isolation and authorisation cases the
other isolation tests don't reach.

1. Another organisation's records through routes nobody tested at unit level
   (bulk grading, retention, file limits, custom domains, kiosks, dry runs,
   logic checks, bell notifications, extra assigned units, unit heads).
2. Inside one organisation: role escalation by people who hold roles:* or
   employees:* but not the admin role, and the unit limit on reviewers.
   Tests marked xfail(strict) show a defect: they turn red once it's fixed,
   so the marker can come off.
"""

from types import SimpleNamespace

import pytest

from modules.custom_domains import repository as domains_repo
from modules.employees import repository as employees_repo
from modules.employees.model import Employee
from modules.files import repository as files_repo
from modules.forms import repository as forms_repo
from modules.kiosks import repository as kiosks_repo
from modules.kiosks.model import Kiosk
from modules.notifications import repository as notifications_repo
from modules.retention import repository as retention_repo
from modules.roles import repository as roles_repo
from modules.roles.model import Permission, Role, RolePermission
from modules.submissions import repository as subs_repo
from modules.units import repository as units_repo
from tests.conftest import employee_token, make_form, make_submission

MINE, THEIRS = 10, 20


def _code(res):
    return res.json().get("error")


def _admin(**kw):
    return employee_token(id=1, organisation_id=MINE, is_admin=True, unit_id=1, assigned_unit_ids=[1], **kw)


# --- 1. another organisation's records ------------------------------------------------


def test_bulk_grading_another_organisations_response_is_404_and_grades_nothing(client, db, monkeypatch):
    theirs = make_submission(make_form(organisation_id=THEIRS, created_by=99), status="submitted")
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: theirs)
    res = client.post("/submissions/grading/bulk", headers=_admin(),
                      json={"items": [{"submission_id": theirs.id, "questions": {"102": {"points": 1}}}]})
    assert res.status_code == 404 and _code(res) == "submissions.not_found"
    assert db.commits == 0 and theirs.grading is None


def test_bulk_grading_refuses_everything_when_one_response_is_another_organisations(client, db, monkeypatch):
    mine = make_submission(make_form(), id=501, status="submitted")
    theirs = make_submission(make_form(organisation_id=THEIRS, created_by=99), id=502, status="submitted")
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: {501: mine, 502: theirs}.get(sid))
    res = client.post("/submissions/grading/bulk", headers=_admin(), json={"items": [
        {"submission_id": 501, "questions": {"102": {"points": 1}}},
        {"submission_id": 502, "questions": {"102": {"points": 1}}},
    ]})
    assert res.status_code == 404
    assert db.commits == 0 and mine.grading is None


@pytest.mark.parametrize("method, path", [
    ("GET", "/retention/customers/5/export"),
    ("POST", "/retention/customers/5/erase"),
])
def test_retention_looks_the_customer_up_in_the_callers_organisation(client, monkeypatch, method, path):
    seen = {}
    monkeypatch.setattr(retention_repo, "get_customer",
                        lambda db, *, organisation_id, customer_id: seen.update(org=organisation_id) or None)
    res = client.request(method, path, headers=_admin(), json={} if method == "POST" else None)
    assert res.status_code == 404 and seen["org"] == MINE


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_an_org_admin_cannot_set_another_organisations_file_limits(client, db, method):
    res = client.request(method, f"/files/limits/form_media?organisation_id={THEIRS}", headers=_admin(),
                         json={"max_mb": 1} if method == "PUT" else None)
    assert res.status_code == 403 and _code(res) == "files.limits_admin_only"
    assert db.commits == 0 and db.added == []


def test_reading_file_limits_of_another_organisation_gives_your_own(client, monkeypatch):
    seen = {}
    monkeypatch.setattr(files_repo, "limits_for",
                        lambda db, *, organisation_id, purpose: seen.update(org=organisation_id) or (None, None))
    res = client.get(f"/files/limits/form_media?organisation_id={THEIRS}", headers=_admin())
    assert res.status_code == 200 and seen["org"] == MINE


def test_a_platform_admin_reads_another_organisations_file_limits(client, monkeypatch):
    seen = {}
    monkeypatch.setattr(files_repo, "limits_for",
                        lambda db, *, organisation_id, purpose: seen.update(org=organisation_id) or (None, None))
    headers = employee_token(organisation_id=MINE, is_platform_admin=True)
    assert client.get(f"/files/limits/form_media?organisation_id={THEIRS}", headers=headers).status_code == 200
    assert seen["org"] == THEIRS


@pytest.mark.parametrize("method, path", [
    ("POST", "/custom-domains/3/check"),
    ("DELETE", "/custom-domains/3"),
])
def test_another_organisations_custom_domain_is_404(client, db, monkeypatch, method, path):
    row = SimpleNamespace(id=3, organisation_id=THEIRS, hostname="forms.other.test", status="pending")
    monkeypatch.setattr(domains_repo, "get_domain", lambda db, did: row)
    res = client.request(method, path, headers=_admin())
    assert res.status_code == 404 and _code(res) == "custom_domains.not_found"
    assert db.commits == 0 and db.deleted == []


@pytest.mark.parametrize("change", [{"form_id": 7}, {"unit_id": 3}])
def test_a_kiosk_cant_be_moved_onto_another_organisations_form_or_branch(client, db, monkeypatch, change):
    kiosk = Kiosk(id=4, organisation_id=MINE, form_id=1, unit_id=2, name="K", is_active=True)
    monkeypatch.setattr(kiosks_repo, "get_kiosk", lambda db, kid: kiosk)
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: make_form(organisation_id=THEIRS))
    monkeypatch.setattr(units_repo, "get_unit",
                        lambda db, uid: SimpleNamespace(id=uid, organisation_id=THEIRS, type="branch", is_active=True))
    res = client.patch("/kiosks/4", headers=_admin(permissions=["kiosks:update"]), json=change)
    assert res.status_code == 404
    assert (kiosk.form_id, kiosk.unit_id) == (1, 2) and db.commits == 0


@pytest.mark.parametrize("method, path, body", [
    ("POST", "/forms/7/dry-run", {}),
    ("GET", "/forms/7/logic-check", None),
])
def test_dry_runs_and_logic_checks_of_another_organisations_form_are_404(client, monkeypatch, method, path, body):
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: make_form(organisation_id=THEIRS))
    res = client.request(method, path, headers=_admin(permissions=["forms:read"]), json=body)
    assert res.status_code == 404


def test_marking_a_notification_unread_only_touches_the_callers_own(client, db, monkeypatch):
    seen = {}

    def mark_unread(db, *, recipient_id, notification_id):
        seen.update(recipient=recipient_id, id=notification_id)
        return 0  # someone else's: no row of the caller's matched

    monkeypatch.setattr(notifications_repo, "mark_unread", mark_unread)
    res = client.post("/notifications/77/unread", headers=employee_token(id=3, organisation_id=MINE))
    assert res.status_code == 404 and seen == {"recipient": 3, "id": 77}


def test_marking_notifications_read_only_touches_the_callers_own(client, monkeypatch):
    seen = {}
    monkeypatch.setattr(notifications_repo, "mark_read",
                        lambda db, *, recipient_id, at, ids=None: seen.update(recipient=recipient_id, ids=ids) or 0)
    monkeypatch.setattr(notifications_repo, "unread_count", lambda db, *, recipient_id: 0)
    res = client.post("/notifications/77/read", headers=employee_token(id=3, organisation_id=MINE))
    assert res.status_code in (200, 404) and seen["recipient"] == 3


@pytest.fixture
def staff(monkeypatch):
    """Employee 5 of organisation 10, in unit 1."""
    person = Employee(id=5, organisation_id=MINE, unit_id=1, role_id=None, first_name="F", last_name="L",
                      username="u5", email="u5@x.co", is_active=True, assigned_units=[])
    monkeypatch.setattr(employees_repo, "get_employee", lambda db, eid: person if eid == 5 else None)
    monkeypatch.setattr(employees_repo, "update_employee",
                        lambda db, e, data: [setattr(e, k, v) for k, v in data.items()] and e)
    return person


def test_extra_assigned_units_must_be_the_organisations(client, db, staff, monkeypatch):
    seen = {}
    monkeypatch.setattr(units_repo, "unit_ids_in_organisation",
                        lambda db, ids, org: seen.update(org=org, ids=list(ids)) or set())
    res = client.patch("/employees/5", headers=_admin(permissions=["employees:update"]), json={"assigned_units": [900]})
    assert res.status_code == 404 and _code(res) == "units.id_not_found"
    assert seen == {"org": MINE, "ids": [900]} and staff.assigned_units == [] and db.commits == 0


def test_a_unit_head_must_be_the_organisations_employee(client, db, monkeypatch):
    unit = SimpleNamespace(id=1, organisation_id=MINE, parent_unit_id=None, head_employee_id=None, external_id=None)
    monkeypatch.setattr(units_repo, "get_unit", lambda db, uid: unit if uid == 1 else None)
    monkeypatch.setattr(employees_repo, "get_employee",
                        lambda db, eid: SimpleNamespace(id=eid, organisation_id=THEIRS))
    res = client.patch("/units/1", headers=_admin(permissions=["units:update"]), json={"head_employee_id": 8})
    assert res.status_code == 404 and _code(res) == "units.head_not_found"
    assert unit.head_employee_id is None and db.commits == 0


# --- 2. inside one organisation: role escalation ---------------------------------------

PERMS = {
    1: Permission(id=1, resource="roles", action="read"),
    2: Permission(id=2, resource="roles", action="update"),
    3: Permission(id=3, resource="employees", action="delete"),
    4: Permission(id=4, resource="employees", action="read"),
    5: Permission(id=5, resource="employees", action="create"),
    6: Permission(id=6, resource="employees", action="update"),
    7: Permission(id=7, resource="audit", action="read"),
}


def _role(rid, name, perm_ids, *, system=False):
    role = Role(id=rid, name=name, is_system=system, organisation_id=MINE)
    role.role_permissions = [RolePermission(role_id=rid, permission_id=p, permission=PERMS[p]) for p in perm_ids]
    role.employees = []
    return role


@pytest.fixture
def roles(monkeypatch):
    """Role 2 'keeper' holds roles:read and roles:update; role 3 'strong'
    holds everything in PERMS; role 4 'hr' holds employees:read/create/update;
    role 5 'viewer' holds roles:read."""
    table = {2: _role(2, "keeper", [1, 2]), 3: _role(3, "strong", list(PERMS)), 4: _role(4, "hr", [4, 5, 6]),
             5: _role(5, "viewer", [1])}

    def add(db, role, *, permission_ids, updated_by):
        have = {rp.permission_id for rp in role.role_permissions}
        role.role_permissions += [RolePermission(role_id=role.id, permission_id=p, permission=PERMS[p])
                                  for p in permission_ids if p not in have]

    def replace(db, role, *, permission_ids, updated_by):
        role.role_permissions = [RolePermission(role_id=role.id, permission_id=p, permission=PERMS[p])
                                 for p in permission_ids]

    monkeypatch.setattr(roles_repo, "get_role", lambda db, rid, oid: table.get(rid) if oid == MINE else None)
    monkeypatch.setattr(roles_repo, "get_role_by_name", lambda db, name, oid: None)
    monkeypatch.setattr(roles_repo, "get_permission", lambda db, pid: PERMS.get(pid))
    monkeypatch.setattr(roles_repo, "list_permissions_by_ids", lambda db, ids: [PERMS[i] for i in ids if i in PERMS])
    monkeypatch.setattr(roles_repo, "add_role_permissions", add)
    monkeypatch.setattr(roles_repo, "replace_role_permissions", replace)
    return table


def _keeper():
    # holds role 2 itself
    return employee_token(id=4, organisation_id=MINE, role_id=2, unit_id=1, assigned_unit_ids=[1],
                          permissions=["roles:read", "roles:update"])


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_a_role_keeper_may_still_grant_what_they_hold(client, roles, method):
    # to a role no stronger than theirs; their own role is the admin's (below)
    res = client.request(method, "/roles/5/permissions", headers=_keeper(), json={"permission_ids": [1, 2]})
    assert res.status_code == 200, res.text
    assert {rp.permission_id for rp in roles[5].role_permissions} == {1, 2}


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_a_role_keeper_cannot_grant_permissions_they_dont_hold(client, roles, method):
    res = client.request(method, "/roles/2/permissions", headers=_keeper(), json={"permission_ids": [1, 2, 3, 7]})
    assert res.status_code == 403
    assert {rp.permission_id for rp in roles[2].role_permissions} == {1, 2}


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_a_role_keeper_cannot_grant_others_what_they_dont_hold(client, db, roles, method):
    res = client.request(method, "/roles/5/permissions", headers=_keeper(), json={"permission_ids": [3]})
    assert res.status_code == 403 and _code(res) == "roles.grant_not_held"
    assert {rp.permission_id for rp in roles[5].role_permissions} == {1} and db.commits == 0


@pytest.mark.parametrize("method, path, body", [
    ("POST", "/roles/2/permissions", {"permission_ids": [1]}),
    ("PUT", "/roles/2/permissions", {"permission_ids": [1, 2]}),
    ("DELETE", "/roles/2/permissions/1", None),
])
def test_a_role_keeper_cannot_change_their_own_roles_permissions(client, db, roles, method, path, body):
    res = client.request(method, path, headers=_keeper(), json=body)
    assert res.status_code == 403 and _code(res) == "roles.own_role_locked"
    assert {rp.permission_id for rp in roles[2].role_permissions} == {1, 2} and db.commits == 0


@pytest.mark.parametrize("method, path, body", [
    ("POST", "/roles/3/permissions", {"permission_ids": [1]}),
    ("PUT", "/roles/3/permissions", {"permission_ids": [1]}),
    ("DELETE", "/roles/3/permissions/7", None),
])
def test_a_role_keeper_cannot_change_a_stronger_role(client, db, roles, method, path, body):
    res = client.request(method, path, headers=_keeper(), json=body)
    assert res.status_code == 403 and _code(res) == "roles.stronger_role"
    assert {rp.permission_id for rp in roles[3].role_permissions} == set(PERMS) and db.commits == 0


def test_an_admin_changes_any_role_and_their_own(client, roles):
    headers = employee_token(id=1, organisation_id=MINE, role_id=2, is_admin=True, permissions=["roles:update"])
    assert client.post("/roles/2/permissions", headers=headers, json={"permission_ids": [7]}).status_code == 200
    assert client.put("/roles/3/permissions", headers=headers, json={"permission_ids": [1]}).status_code == 200


def test_a_role_maker_cannot_create_a_role_stronger_than_their_own(client, db, roles, monkeypatch):
    def create_role(db, *, name, is_system, organisation_id):
        roles[9] = _role(9, name, [])
        return roles[9]

    monkeypatch.setattr(roles_repo, "create_role", create_role)
    headers = employee_token(id=4, organisation_id=MINE, permissions=["roles:read", "roles:create"])
    res = client.post("/roles", headers=headers, json={"name": "mine", "permission_ids": [3, 7]})
    assert res.status_code == 403 and _code(res) == "roles.grant_not_held"
    assert 9 not in roles and db.commits == 0
    # what they hold is fine
    res = client.post("/roles", headers=headers, json={"name": "mine", "permission_ids": [1]})
    assert res.status_code == 201, res.text


@pytest.fixture
def hiring(monkeypatch, roles):
    people = {}
    monkeypatch.setattr(employees_repo, "get_employee_by_email", lambda db, e: None)
    monkeypatch.setattr(employees_repo, "get_employee_by_username", lambda db, u: None)
    monkeypatch.setattr(units_repo, "unit_ids_in_organisation", lambda db, ids, org: set(ids))

    def create_employee(db, **kw):
        kw["password"] = kw.pop("password_hash")
        person = Employee(id=60, **kw)
        people[60] = person
        return person

    monkeypatch.setattr(employees_repo, "create_employee", create_employee)
    monkeypatch.setattr(employees_repo, "get_employee", lambda db, eid: people.get(eid))
    monkeypatch.setattr(employees_repo, "update_employee",
                        lambda db, e, data: [setattr(e, k, v) for k, v in data.items()] and e)
    return people


def _hr():
    return employee_token(id=4, organisation_id=MINE, role_id=4, unit_id=1, assigned_unit_ids=[1],
                          permissions=["employees:read", "employees:create", "employees:update"])


NEW = {"first_name": "Sock", "last_name": "Puppet", "username": "sock", "email": "sock@x.co",
       "password": "secret123", "unit_id": 1}


def test_hr_may_create_an_account_with_a_role_no_stronger_than_theirs(client, hiring):
    res = client.post("/employees", headers=_hr(), json={**NEW, "role_id": 4})
    assert res.status_code == 201, res.text


def test_hr_cannot_create_an_account_with_a_stronger_role(client, hiring):
    res = client.post("/employees", headers=_hr(), json={**NEW, "role_id": 3})
    assert res.status_code == 403
    assert hiring == {}


def test_hr_cannot_give_a_colleague_a_stronger_role(client, hiring):
    hiring[61] = Employee(id=61, organisation_id=MINE, unit_id=1, role_id=4, first_name="C", last_name="L",
                          username="c", email="c@x.co", is_active=True, assigned_units=[])
    res = client.patch("/employees/61", headers=_hr(), json={"role_id": 3})
    assert res.status_code == 403
    assert hiring[61].role_id == 4


def test_hr_cannot_change_the_email_of_someone_with_a_stronger_role(client, hiring):
    hiring[62] = Employee(id=62, organisation_id=MINE, unit_id=1, role_id=3, first_name="S", last_name="T",
                          username="s", email="strong@x.co", is_active=True, assigned_units=[])
    res = client.patch("/employees/62", headers=_hr(), json={"email": "mine@x.co"})
    assert res.status_code == 403
    assert hiring[62].email == "strong@x.co"


# --- 2. inside one organisation: units --------------------------------------------------


def _reviewer():
    # a unit manager who reviews responses (the default manager role), unit 1 and below
    return employee_token(id=4, organisation_id=MINE, unit_id=1, assigned_unit_ids=[1, 2],
                          permissions=["submissions:read", "forms:read"])


def test_a_unit_reviewers_submission_list_is_limited_to_their_units(client, monkeypatch):
    seen = {}
    monkeypatch.setattr(subs_repo, "list_submissions", lambda db, **kw: seen.update(kw) or [])
    monkeypatch.setattr(subs_repo, "count_submissions", lambda db, **kw: 0)
    assert client.get("/submissions?form_id=7", headers=_reviewer()).status_code == 200
    # a unit limit, in whatever form the fix passes it
    sql = " ".join(str(c) for c in seen.get("conditions") or [])
    assert seen.get("unit_ids") or "unit_id" in sql


def test_a_unit_reviewer_cannot_open_a_response_from_another_unit(client, monkeypatch):
    from modules.results import service as results_service

    form = make_form(type="questionnaire", created_by=99)
    sub = make_submission(form, user_id=98, status="submitted")
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub)
    monkeypatch.setattr(results_service, "unit_of", lambda db, sid: 9)  # counted under unit 9, not theirs
    res = client.get(f"/submissions/{sub.id}/detail", headers=_reviewer())
    assert res.status_code in (403, 404)


def test_an_admin_reads_every_unit(client, monkeypatch):
    seen = {}
    monkeypatch.setattr(subs_repo, "list_submissions", lambda db, **kw: seen.update(kw) or [])
    monkeypatch.setattr(subs_repo, "count_submissions", lambda db, **kw: 0)
    assert client.get("/submissions?form_id=7", headers=_admin()).status_code == 200
    assert seen["organisation_id"] == MINE and seen.get("user_id") is None


def test_an_employee_without_a_unit_lists_nobody(client, monkeypatch):
    seen = {}
    monkeypatch.setattr(employees_repo, "list_employees", lambda db, **kw: seen.update(kw) or [])
    monkeypatch.setattr(employees_repo, "count_employees", lambda db, **kw: 0)
    headers = employee_token(id=4, organisation_id=MINE, unit_id=None, assigned_unit_ids=[],
                             permissions=["employees:read"])
    assert client.get("/employees", headers=headers).status_code == 200
    assert seen["organisation_id"] == MINE
    assert seen["unit_ids"] is not None  # None means every unit


def test_the_employee_lookup_without_a_unit_finds_nobody(client, monkeypatch):
    from modules.shared.lookup import route as lookup_route

    seen = {}
    monkeypatch.setattr(lookup_route, "search_employees", lambda db, **kw: seen.update(kw) or [])
    headers = employee_token(id=4, organisation_id=MINE, unit_id=None, assigned_unit_ids=[])
    assert client.get("/lookups/employees", headers=headers).status_code == 200
    assert seen["unit_ids"] == [] and seen["organisation_id"] == MINE


# --- fixes of the ship review: more of H1/H2, M5 and the suspected ones ------------------


@pytest.mark.parametrize("method, body", [
    ("PATCH", {"is_active": False}),
    ("PATCH", {"first_name": "X"}),
    ("DELETE", None),
])
def test_hr_cannot_change_or_remove_someone_with_a_stronger_role(client, db, hiring, method, body):
    hiring[62] = Employee(id=62, organisation_id=MINE, unit_id=1, role_id=3, first_name="S", last_name="T",
                          username="s", email="strong@x.co", is_active=True, assigned_units=[])
    headers = employee_token(id=4, organisation_id=MINE, role_id=4, unit_id=1, assigned_unit_ids=[1],
                             permissions=["employees:read", "employees:create", "employees:update",
                                          "employees:delete"])
    res = client.request(method, "/employees/62", headers=headers, json=body)
    assert res.status_code == 403 and _code(res) == "employees.stronger_account"
    assert hiring[62].is_active is True and hiring[62].first_name == "S" and db.commits == 0 and db.deleted == []


def test_hr_still_edits_a_colleague_no_stronger_than_them(client, hiring):
    hiring[61] = Employee(id=61, organisation_id=MINE, unit_id=1, role_id=4, first_name="C", last_name="L",
                          username="c", email="c@x.co", is_active=True, assigned_units=[])
    res = client.patch("/employees/61", headers=_hr(), json={"first_name": "Cee"})
    assert res.status_code == 200, res.text


def test_an_admin_gives_any_role(client, hiring):
    headers = _admin(permissions=["employees:create"])
    assert client.post("/employees", headers=headers, json={**NEW, "role_id": 3}).status_code == 201


@pytest.mark.parametrize("admin, expected", [(True, None), (False, [])])
def test_only_an_admin_without_a_unit_lists_the_whole_organisation(client, monkeypatch, admin, expected):
    seen = {}
    monkeypatch.setattr(employees_repo, "list_employees", lambda db, **kw: seen.update(kw) or [])
    monkeypatch.setattr(employees_repo, "count_employees", lambda db, **kw: 0)
    headers = employee_token(id=4, organisation_id=MINE, is_admin=admin, permissions=["employees:read"])
    assert client.get("/employees", headers=headers).status_code == 200
    assert seen["unit_ids"] == expected


# M5: a unit's reviewer, every path to a response

def _sub_in_unit(monkeypatch, unit):
    form = make_form(type="questionnaire", created_by=99)
    sub = make_submission(form, user_id=98, status="submitted", subject_unit_id=unit)
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub)
    monkeypatch.setattr(subs_repo, "save", lambda db, s: s)
    return sub


def test_a_unit_reviewer_opens_a_response_of_their_unit(client, monkeypatch):
    sub = _sub_in_unit(monkeypatch, 2)
    assert client.get(f"/submissions/{sub.id}/detail", headers=_reviewer()).status_code == 200
    assert client.get(f"/submissions/{sub.id}", headers=_reviewer()).status_code == 200


@pytest.mark.parametrize("method, path, body", [
    ("GET", "/submissions/500", None),
    ("PUT", "/submissions/500/review", {"status": "in_review"}),
    ("POST", "/submissions/500/reveal", None),
    ("PUT", "/submissions/500/grading", {"questions": {}}),
    ("POST", "/submissions/grading/bulk", {"items": [{"submission_id": 500, "questions": {"101": {"points": 1}}}]}),
])
def test_another_units_response_is_missing_for_a_unit_reviewer(client, db, monkeypatch, method, path, body):
    sub = _sub_in_unit(monkeypatch, 9)
    headers = employee_token(id=4, organisation_id=MINE, unit_id=1, assigned_unit_ids=[1, 2],
                             permissions=["submissions:read", "submissions:update", "forms:read"])
    res = client.request(method, path, headers=headers, json=body)
    assert res.status_code == 404 and _code(res) == "submissions.not_found"
    assert sub.review_status is None and sub.results_revealed is False and db.commits == 0


@pytest.mark.parametrize("method, path, body", [
    ("GET", "/submissions/500", None),
    ("GET", "/submissions/500/detail", None),
    ("PUT", "/submissions/500/review", {"status": "in_review"}),
    ("POST", "/submissions/500/reveal", None),
])
def test_a_response_stays_with_the_unit_it_was_answered_in(client, db, monkeypatch, method, path, body):
    """As the list and results count it: West's (1), not the one its
    respondent has moved to since, East (9)."""
    from modules.results import repository as results_repo

    sub = _sub_in_unit(monkeypatch, None)
    sub.employee = Employee(id=98, organisation_id=MINE, first_name="M", last_name="V", unit_id=9)
    monkeypatch.setattr(results_repo, "unit_of_values", lambda db, sid: 1)

    def ask(unit):
        return client.request(method, path, json=body, headers=employee_token(
            id=4, organisation_id=MINE, unit_id=unit, assigned_unit_ids=[unit],
            permissions=["submissions:read", "submissions:update", "forms:read"]))

    east = ask(9)
    assert east.status_code == 404 and _code(east) == "submissions.not_found"
    assert sub.review_status is None and sub.results_revealed is False and db.commits == 0
    west = ask(1)
    assert west.status_code == 200, west.text


def test_an_admin_and_the_forms_creator_open_any_units_response(client, monkeypatch):
    sub = _sub_in_unit(monkeypatch, 9)
    assert client.get("/submissions/500/detail", headers=_admin()).status_code == 200
    creator = employee_token(id=99, organisation_id=MINE, unit_id=1, assigned_unit_ids=[1])
    assert client.get("/submissions/500/detail", headers=creator).status_code == 200


def test_a_unit_reviewers_customer_responses_are_their_units(client, monkeypatch):
    from modules.customers import service as customers_service

    seen = {}
    monkeypatch.setattr(customers_service, "ensure_customer", lambda db, cid, org: None)
    monkeypatch.setattr(subs_repo, "list_submissions", lambda db, **kw: seen.update(kw) or [])
    monkeypatch.setattr(subs_repo, "count_submissions", lambda db, **kw: 0)
    from modules.auth.dto import EmployeePrincipal

    viewer = EmployeePrincipal(id=4, jti="t", organisation_id=MINE, unit_id=1, assigned_unit_ids=[1],
                               permissions=["submissions:read"])
    customers_service.list_responses(None, customer_id=5, viewer=viewer, limit=10, offset=0)
    assert "unit_id" in " ".join(str(c) for c in seen["conditions"])
    customers_service.list_responses(None, customer_id=5, viewer=viewer.model_copy(update={"is_admin": True}),
                                     limit=10, offset=0)
    # only the one that leaves out forms that are anonymous now
    [only] = seen["conditions"]
    assert "unit_id" not in str(only) and "forms.settings" in str(only)


# units:update: moving a unit

@pytest.fixture
def tree(monkeypatch):
    """Units 1 (root) > 2, and 3 (another branch, not the keeper's)."""
    from modules.units.model import Unit

    table = {i: Unit(id=i, organisation_id=MINE, name=f"U{i}", type="branch", parent_unit_id=p, is_active=True)
             for i, p in ((1, None), (2, 1), (3, None))}
    monkeypatch.setattr(units_repo, "get_unit", lambda db, uid: table.get(uid))
    monkeypatch.setattr(units_repo, "get_descendant_unit_ids", lambda db, uid: [uid])
    monkeypatch.setattr(units_repo, "update_unit",
                        lambda db, u, data: [setattr(u, k, v) for k, v in data.items()] and u)
    return table


def _unit_keeper():
    return employee_token(id=4, organisation_id=MINE, unit_id=2, assigned_unit_ids=[2],
                          permissions=["units:update"])


@pytest.mark.parametrize("unit, parent", [(3, 2), (2, 3)])
def test_a_unit_keeper_moves_only_their_units_under_theirs(client, db, tree, unit, parent):
    res = client.patch(f"/units/{unit}", headers=_unit_keeper(), json={"parent_unit_id": parent})
    assert res.status_code == 403 and _code(res) == "units.move_outside_scope"
    assert tree[3].parent_unit_id is None and tree[2].parent_unit_id == 1 and db.commits == 0


def test_an_admin_moves_any_unit(client, tree):
    assert client.patch("/units/3", headers=_admin(permissions=["units:update"]),
                        json={"parent_unit_id": 2}).status_code == 200
    assert tree[3].parent_unit_id == 2


# /lookups/forms

def test_the_form_lookup_needs_a_reason(client, monkeypatch):
    from modules.shared.lookup import route as lookup_route

    seen = {}
    monkeypatch.setattr(lookup_route, "search_forms", lambda db, **kw: seen.update(kw) or [])
    nobody = employee_token(id=4, organisation_id=MINE, unit_id=1, assigned_unit_ids=[1])
    assert client.get("/lookups/forms", headers=nobody).status_code == 403
    # the kiosk screen's picker: their units' forms (and those for everyone)
    kiosks = employee_token(id=4, organisation_id=MINE, unit_id=1, assigned_unit_ids=[1, 2],
                            permissions=["kiosks:update"])
    assert client.get("/lookups/forms", headers=kiosks).status_code == 200
    assert seen["allowed_unit_ids"] == [1, 2] and seen["organisation_id"] == MINE
    # who reads every form anyway
    readers = employee_token(id=4, organisation_id=MINE, unit_id=1, assigned_unit_ids=[1], permissions=["forms:read"])
    assert client.get("/lookups/forms", headers=readers).status_code == 200
    assert seen["allowed_unit_ids"] is None


# subject options: what the form's subject question needs

def test_a_forms_subject_options_are_its_units_people(client, monkeypatch):
    import modules.shared.lookup.employee_lookup as lookup

    form = make_form(type="questionnaire", created_by=99, assigned_to_units=[2])
    form.settings = {**(form.settings or {}), "subject": {"employee": "optional"}}
    sub = make_submission(form, user_id=4)
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub)
    monkeypatch.setattr(units_repo, "descendants_in_organisation", lambda db, ids, org: {*ids, 5})
    seen = {}
    monkeypatch.setattr(lookup, "search_employees", lambda db, **kw: seen.update(kw) or [])
    headers = employee_token(id=4, organisation_id=MINE, unit_id=2, assigned_unit_ids=[2])
    assert client.get("/submissions/500/subject-options?kind=employee", headers=headers).status_code == 200
    assert seen["unit_ids"] == [2, 5] and seen["organisation_id"] == MINE


def test_a_pick_outside_the_forms_units_is_refused(db, monkeypatch):
    from common.errors import AppError
    from modules.submissions import subject as subjects

    form = make_form(type="questionnaire", assigned_to_units=[2])
    form.settings = {**(form.settings or {}), "subject": {"employee": "optional"}}
    monkeypatch.setattr(units_repo, "descendants_in_organisation", lambda db, ids, org: set(ids))
    monkeypatch.setattr(employees_repo, "get_employee", lambda db, eid: SimpleNamespace(
        id=eid, organisation_id=form.organisation_id, is_active=True, unit_id=7))
    with pytest.raises(AppError) as err:
        subjects.picked(db, form, employee_id=8, unit_id=None)
    assert err.value.code == "submissions.subject_not_found"


# assignments: their units, and the audit log

def test_assignments_of_a_unit_keeper_are_their_units(client, monkeypatch):
    from modules.assignments import repository as assignments_repo

    seen = {}
    monkeypatch.setattr(assignments_repo, "list_assignments", lambda db, **kw: seen.update(kw) or [])
    monkeypatch.setattr(assignments_repo, "count_assignments", lambda db, **kw: 0)
    headers = employee_token(id=4, organisation_id=MINE, unit_id=1, assigned_unit_ids=[1, 2],
                             permissions=["assignments:read"])
    assert client.get("/assignments", headers=headers).status_code == 200
    assert seen["unit_ids"] == [1, 2] and seen["organisation_id"] == MINE
    assert client.get("/assignments", headers=_admin(permissions=["assignments:read"])).status_code == 200
    assert seen["unit_ids"] is None


def test_another_units_assignment_is_missing_for_a_unit_keeper(client, db, monkeypatch):
    from modules.assignments import repository as assignments_repo

    row = SimpleNamespace(id=5, unit_id=9, unit=SimpleNamespace(organisation_id=MINE))
    monkeypatch.setattr(assignments_repo, "get_assignment", lambda db, aid: row)
    headers = employee_token(id=4, organisation_id=MINE, unit_id=1, assigned_unit_ids=[1],
                             permissions=["assignments:read", "assignments:update", "assignments:delete"])
    for method in ("GET", "PATCH", "DELETE"):
        kw = {"json": {"description": "x"}} if method == "PATCH" else {}
        assert client.request(method, "/assignments/5", headers=headers, **kw).status_code == 404
    assert db.commits == 0 and db.deleted == []


def test_an_assignment_is_audited(client, db, monkeypatch):
    from modules.assignments.model import Assignment
    from modules.audit.model import AuditEvent
    from modules.units.model import Unit

    unit = Unit(id=1, organisation_id=MINE, name="U")
    person = Employee(id=7, organisation_id=MINE, unit_id=1)

    def get(model, oid):
        return {"Employee": person, "Unit": unit}[model.__name__] if oid in (1, 7) else None

    monkeypatch.setattr(db, "get", get, raising=False)
    from datetime import datetime, timezone

    real_flush = db.flush

    def flush():
        for o in db.added:
            if isinstance(o, Assignment):
                o.unit, o.assigned_at = unit, datetime(2026, 1, 1, tzinfo=timezone.utc)
        real_flush()

    monkeypatch.setattr(db, "flush", flush)
    res = client.post("/assignments", headers=_admin(permissions=["assignments:create"]),
                      json={"user_id": 7, "unit_id": 1, "description": "cover"})
    assert res.status_code == 201, res.text
    [event] = [o for o in db.added if isinstance(o, AuditEvent)]
    assert event.action == "assignment.created" and event.organisation_id == MINE and db.commits == 1


# M5 for uploads: a reviewer of another unit can't open a response's attached files either
@pytest.mark.parametrize("in_units", [True, False])
def test_submission_files_follow_the_reviewer_unit_limit(monkeypatch, in_units):
    from modules.auth.dto import EmployeePrincipal
    from modules.files import service as files_service
    from modules.files.model import StoredFile
    from modules.forms import access as form_access
    from modules.submissions import service as subs_service
    from common.errors import AppError

    form = make_form()
    submission = make_submission(form, user_id=2)
    submission.form = form
    file = StoredFile(
        id=1, organisation_id=form.organisation_id, purpose="form_answer", provider="s3", key="k/1",
        name="f", content_type="image/png", size=1, status="ready", form_id=form.id, field_id=1,
        attached_type="submission", attached_id=submission.id,
    )
    reviewer = EmployeePrincipal(
        id=9, jti="j", organisation_id=form.organisation_id, permissions=["submissions:read"],
        unit_id=2, assigned_unit_ids=[2],
    )
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, id: submission)
    monkeypatch.setattr(form_access, "can_review", lambda actor, f: True)
    monkeypatch.setattr(subs_service, "in_reviewer_units", lambda db, s, p: in_units)
    # nor does a workflow ask them about it (E3.7)
    monkeypatch.setattr("modules.workflow_tasks.repository.submission_tasks", lambda db, submission_id, org: [])
    if in_units:
        files_service._ensure_can_view(None, file, reviewer)
    else:
        with pytest.raises(AppError) as err:
            files_service._ensure_can_view(None, file, reviewer)
        assert err.value.status_code == 404
