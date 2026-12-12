"""E2.5: Excel imports of employees, units and customers (T2.5.5, T2.5.6).
A file is checked whole and saved whole: any problem means nothing is
written, and each problem names its row and column. Rows only ever match
the importing organisation's records."""

import io

import pytest
from openpyxl import Workbook, load_workbook

from modules.customers.model import Customer
from modules.employees.model import Employee
from modules.imports import repository as imports_repo
from modules.roles.model import Role
from modules.units.model import Unit
from modules.roles.permissions import PermissionKey
from tests.conftest import employee_token

# an admin's token carries every permission
ALL = [f"{r}:{a}" for r, a in PermissionKey.all_pairs()]

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
ADMIN = employee_token(id=1, organisation_id=10, is_admin=True, assigned_unit_ids=[3, 4], permissions=ALL)
MANAGER = employee_token(id=2, organisation_id=10, assigned_unit_ids=[3],
                         permissions=["employees:create", "employees:update", "employees:read"])


def sheet(header, *rows) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "data"
    ws.append(header)
    for row in rows:
        ws.append(list(row))
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def upload(client, kind, data, *, commit=False, headers=ADMIN, password=None):
    form = {"commit": "true" if commit else "false"}
    if password:
        form["password"] = password
    return client.post(f"/{kind}/import", headers=headers, data=form, files={"file": ("f.xlsx", data, XLSX)})


def errors(res):
    return [(e["row"], e["column"], e["code"]) for e in res.json()["errors"]]


ADMIN_ROLE = Role(id=1, organisation_id=10, name="admin", is_system=True)
AGENT_ROLE = Role(id=2, organisation_id=10, name="agent", is_system=False)


@pytest.fixture
def org(monkeypatch):
    """Org 10: units 3 (Maadi, B-3) and 4; employee 12 in unit 3. Org 20 has bob@."""
    units = [
        Unit(id=3, organisation_id=10, name="Maadi", external_id="B-3", parent_unit_id=None, is_active=True),
        Unit(id=4, organisation_id=10, name="Zamalek", external_id=None, parent_unit_id=3, is_active=True),
    ]
    people = {
        "sara@acme.io": Employee(id=12, organisation_id=10, email="sara@acme.io", first_name="Sara", last_name="Ali",
                                 username="sara", unit_id=3, role_id=2, manager_id=None, is_active=True),
        "bob@other.io": Employee(id=90, organisation_id=20, email="bob@other.io", first_name="Bob", last_name="O",
                                 username="bob", unit_id=9, is_active=True),
    }
    people["sara@acme.io"].role = AGENT_ROLE
    monkeypatch.setattr(imports_repo, "units", lambda db, o: units if o == 10 else [])
    monkeypatch.setattr(imports_repo, "roles_by_name", lambda db, o: {"admin": ADMIN_ROLE, "agent": AGENT_ROLE})
    monkeypatch.setattr(imports_repo, "employees_by_emails",
                        lambda db, emails: {e: people[e] for e in emails if e in people})
    monkeypatch.setattr(imports_repo, "employees_by_usernames",
                        lambda db, names: {p.username: p for p in people.values() if p.username in names})
    monkeypatch.setattr(imports_repo, "employees_by_external_ids", lambda db, o, ids: {})
    monkeypatch.setattr(imports_repo, "manager_ids", lambda db, o: {12: None})
    monkeypatch.setattr(imports_repo, "customers_by_emails", lambda db, o, emails: {})
    monkeypatch.setattr(imports_repo, "customers_by_external_ids", lambda db, o, ids: {})
    return {"units": units, "people": people}


EMP = ["email", "first_name", "last_name", "unit", "role", "manager_email"]


def test_the_template_has_the_header_and_help(client):
    res = client.get("/employees/import/template", headers=ADMIN)
    assert res.status_code == 200 and res.headers["content-type"] == XLSX
    wb = load_workbook(io.BytesIO(res.content))
    assert [c.value for c in wb["data"][1]][:3] == ["email", "first_name", "last_name"]
    assert wb["help"].max_row > 3


def test_a_preview_saves_nothing(client, db, org):
    res = upload(client, "employees", sheet(EMP, ["new@acme.io", "New", "One", "Maadi", "agent", "sara@acme.io"]))
    assert res.status_code == 200, res.text
    assert res.json()["created"] == 1 and res.json()["committed"] is False
    assert db.added == [] and db.commits == 0


def test_a_clean_file_is_saved_in_one_go(client, db, org):
    data = sheet(EMP,
                 ["new@acme.io", "New", "One", "B-3", "agent", "sara@acme.io"],
                 ["sara@acme.io", "Sara", "Ali-Hassan", None, None, None])
    res = upload(client, "employees", data, commit=True, password="secret123")
    assert res.json()["committed"] is True, res.text
    assert (res.json()["created"], res.json()["updated"]) == (1, 1)
    (new,) = [o for o in db.added if isinstance(o, Employee)]
    assert new.organisation_id == 10 and new.unit_id == 3 and new.manager_id == 12 and new.username == "new@acme.io"
    assert org["people"]["sara@acme.io"].last_name == "Ali-Hassan"
    assert db.commits == 1
    assert any(type(o).__name__ == "AuditEvent" and o.action == "import.completed" for o in db.added)


def test_any_problem_means_nothing_is_saved_and_each_is_located(client, db, org):
    data = sheet(EMP,
                 ["ok@acme.io", "Ok", "Row", "Maadi", None, None],
                 ["bob@other.io", "Bob", "O", "Maadi", None, None],      # another organisation's account
                 ["x@acme.io", "X", "Y", "Nowhere", "boss", None],        # unknown unit and role
                 ["not-an-email", "Z", "Z", "Maadi", None, None],
                 ["ok@acme.io", "Dup", "Row", "Maadi", None, None])
    res = upload(client, "employees", data, commit=True)
    assert res.json()["committed"] is False
    assert errors(res) == [
        (3, "email", "imports.email_in_use"),
        (4, "role", "imports.role_not_found"),
        (4, "unit", "imports.unit_not_found"),
        (5, "email", "imports.invalid_email"),
        (6, "email", "imports.duplicate_in_file"),
    ]
    assert db.added == [] and db.commits == 0


def test_rows_follow_the_employee_screens_rules(client, org):
    data = sheet(EMP,
                 ["a@acme.io", "A", "A", "Zamalek", None, None],         # not the manager's unit
                 ["b@acme.io", "B", "B", "Maadi", "admin", None])        # only the admin gives admin
    res = upload(client, "employees", data, headers=MANAGER)
    assert errors(res) == [(2, "unit", "imports.unit_not_assigned"), (3, "role", "imports.admin_role_admin_only")]


def test_reporting_lines_in_a_file_cant_loop(client, org):
    data = sheet(EMP,
                 ["a@acme.io", "A", "A", "Maadi", None, "b@acme.io"],
                 ["b@acme.io", "B", "B", "Maadi", None, "a@acme.io"])
    res = upload(client, "employees", data)
    assert ("imports.manager_loop" in {e[2] for e in errors(res)})


def test_importing_also_needs_the_update_permission(client, org):
    creator = employee_token(id=2, organisation_id=10, assigned_unit_ids=[3], permissions=["employees:create"])
    res = upload(client, "employees", sheet(EMP, ["n@acme.io", "N", "N", "Maadi", None, None]), headers=creator)
    assert res.status_code == 403


def test_a_file_that_isnt_a_workbook_is_refused(client, org):
    res = upload(client, "employees", b"name,email\nx,y")
    assert res.status_code == 422 and res.json()["error"] == "imports.not_a_workbook"


def test_a_wrong_header_is_reported_before_any_row(client, org):
    res = upload(client, "employees", sheet(["emial", "first_name", "last_name"], ["a@acme.io", "A", "B"]))
    assert ("imports.unknown_column" in {e[2] for e in errors(res)}
            and "imports.missing_column" in {e[2] for e in errors(res)})


# ── units ───────────────────────────────────────────────────────────────────

UNITS = ["external_id", "name", "type", "parent"]


def test_units_match_by_external_id_or_a_unique_name(client, db, org):
    data = sheet(UNITS,
                 ["B-3", "Maadi", "branch", None],        # matched by external id
                 ["B-4", "Zamalek", "branch", "B-3"],     # no external id yet: matched by name
                 ["B-5", "Dokki", "branch", "B-4"])       # new, under a row of the file
    res = upload(client, "units", data, commit=True)
    assert res.json()["committed"] is True, res.json()
    assert (res.json()["created"], res.json()["updated"]) == (1, 2)
    maadi, zamalek = org["units"]
    assert zamalek.external_id == "B-4" and zamalek.type == "branch" and maadi.type == "branch"
    (dokki,) = [o for o in db.added if isinstance(o, Unit)]
    assert dokki.organisation_id == 10 and dokki.parent_unit_id == zamalek.id


def test_unit_parents_cant_loop_and_types_are_checked(client, db, org):
    data = sheet(UNITS,
                 ["B-3", "Maadi", "shop", "B-4"],
                 ["B-4", "Zamalek", None, None])     # Zamalek is already under Maadi
    res = upload(client, "units", data, commit=True)
    codes = {e[2] for e in errors(res)}
    assert "imports.type_unknown" in codes
    assert db.commits == 0


# ── customers ───────────────────────────────────────────────────────────────

def test_customers_are_upserted_by_email_inside_the_organisation(client, db, org, monkeypatch):
    known = Customer(id=5, organisation_id=10, email="ann@acme.io", first_name="Ann", last_name="Lee")
    seen = []
    monkeypatch.setattr(imports_repo, "customers_by_emails",
                        lambda db, o, emails: seen.append(o) or ({"ann@acme.io": known} if o == 10 else {}))
    data = sheet(["email", "first_name", "last_name", "phone"],
                 ["ANN@acme.io", "Ann", "Lee", "+20100"],
                 ["new@acme.io", "New", "Customer", None])
    res = upload(client, "customers", data, commit=True,
                 headers=employee_token(id=1, organisation_id=10, is_admin=True, permissions=ALL))
    assert res.json()["committed"] is True and (res.json()["created"], res.json()["updated"]) == (1, 1)
    assert seen == [10] and known.phone == "+20100"
    (new,) = [o for o in db.added if isinstance(o, Customer)]
    assert new.organisation_id == 10 and new.email == "new@acme.io"


def test_a_unit_moved_under_its_own_child_is_a_loop(client, db, org):
    data = sheet(UNITS, ["B-3", "Maadi", None, "Zamalek"])   # Zamalek is under Maadi
    res = upload(client, "units", data, commit=True)
    assert errors(res) == [(2, "parent", "imports.parent_loop")]
    assert db.commits == 0


# ── ship review (H2): no role or account stronger than the importer's own ────

def _strong_role():
    from modules.roles.model import Permission, RolePermission

    role = Role(id=3, organisation_id=10, name="auditor", is_system=False)
    role.role_permissions = [RolePermission(role_id=3, permission_id=70,
                                            permission=Permission(id=70, resource="audit", action="read"))]
    return role


def test_a_manager_gives_no_role_holding_what_they_dont(client, db, org, monkeypatch):
    strong = _strong_role()
    monkeypatch.setattr(imports_repo, "roles_by_name",
                        lambda db, o: {"admin": ADMIN_ROLE, "agent": AGENT_ROLE, "auditor": strong})
    data = sheet(EMP, ["a@acme.io", "A", "A", "Maadi", "auditor", None],
                 ["b@acme.io", "B", "B", "Maadi", "agent", None])
    res = upload(client, "employees", data, commit=True, headers=MANAGER)
    assert errors(res) == [(2, "role", "imports.role_stronger")]
    assert db.added == [] and db.commits == 0
    # the admin may
    assert upload(client, "employees", data, headers=ADMIN).json()["errors"] == []


def test_a_manager_changes_no_account_stronger_than_theirs(client, db, org):
    org["people"]["sara@acme.io"].role = _strong_role()
    data = sheet(EMP, ["sara@acme.io", "Sara", "New", "Maadi", None, None])
    res = upload(client, "employees", data, commit=True, headers=MANAGER)
    assert errors(res) == [(2, "email", "imports.stronger_account")]
    assert org["people"]["sara@acme.io"].last_name == "Ali" and db.commits == 0


# ── ship review: who isn't the admin moves only their units, under theirs ────

def _unit_keeper(units):
    return employee_token(id=2, organisation_id=10, assigned_unit_ids=units,
                          permissions=["units:create", "units:update"])


def test_a_unit_keeper_cant_move_another_unit_under_theirs(client, db, org):
    org["units"].append(Unit(id=5, organisation_id=10, name="Dokki", external_id="B-5", parent_unit_id=None,
                             is_active=True))
    data = sheet(UNITS, ["B-5", "Dokki", None, "Zamalek"])
    res = upload(client, "units", data, commit=True, headers=_unit_keeper([4]))
    assert errors(res) == [(2, "external_id", "imports.unit_not_assigned")]
    assert org["units"][2].parent_unit_id is None and db.commits == 0


def test_a_unit_keeper_cant_move_their_unit_under_another(client, db, org):
    org["units"].append(Unit(id=5, organisation_id=10, name="Dokki", external_id="B-5", parent_unit_id=None,
                             is_active=True))
    data = sheet(UNITS, ["B-5", "Dokki", None, "Zamalek"])
    res = upload(client, "units", data, commit=True, headers=_unit_keeper([5]))
    assert errors(res) == [(2, "parent", "imports.unit_not_assigned")]
    # their own units, kept where they are or under their own: fine
    data = sheet(UNITS, ["B-5", "Dokki 2", None, None])
    assert upload(client, "units", data, headers=_unit_keeper([5])).json()["errors"] == []
