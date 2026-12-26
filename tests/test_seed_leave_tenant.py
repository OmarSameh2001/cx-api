"""T3.1.2: the "Leave Demo" seed. Its data holds together, and writing it is
one commit that a second run doesn't repeat."""

import inspect
import re
from datetime import date, datetime, time, timezone

import pytest

import scripts
import seed_leave
from modules.audit.model import AuditEvent
from modules.calendars.model import BusinessCalendar
from modules.employees.model import Employee
from modules.events.model import OutboxEvent
from modules.forms import repository as forms_repo
from modules.forms.dto import is_scored
from modules.forms.model import Form, FormVersion
from modules.organisations import repository as organisations_repo
from modules.organisations.model import Organisation
from modules.roles import repository as roles_repo
from modules.roles.model import Permission, Role, RolePermission
from modules.roles.permissions import DEFAULT_ROLES, PermissionKey
from modules.units.model import Unit
from seed_leave import HR_PERMISSIONS, HR_ROLE, PEOPLE, UNITS

BY_KEY = {p.key: p for p in PEOPLE}


def managers_of(key: str) -> list[str]:
    """Their manager, that person's manager and so on up, nearest first."""
    chain: list[str] = []
    manager = BY_KEY[key].manager
    while manager is not None:
        assert manager not in chain and manager != key, f"{key}'s managers form a loop"
        chain.append(manager)
        manager = BY_KEY[manager].manager
    return chain


# ── the data ─────────────────────────────────────────────────────────────────

def test_the_form_is_a_valid_unscored_questionnaire_for_employees():
    form = seed_leave.leave_form()
    assert form.type == "questionnaire" and form.submitter_type == ["employee"]
    assert not is_scored(form.type, form.scoring)
    assert [(f.key, f.type, f.is_required) for f in form.fields] == [
        ("leave_type", "single_choice", True),
        ("start_date", "date", True),
        ("end_date", "date", True),
        ("reason", "long_text", False),
    ]
    assert form.fields[0].options == ["Annual", "Sick", "Unpaid"]


def test_units_and_people_are_listed_after_what_they_point_at():
    seen: set[str] = set()
    for unit in UNITS:
        assert unit.parent is None or unit.parent in seen, unit.key
        seen.add(unit.key)
    managers: set[str] = set()
    for person in PEOPLE:
        assert person.unit in seen, person.key
        assert person.manager is None or person.manager in managers, person.key
        managers.add(person.key)
    assert len(seen) == len(UNITS) and len(managers) == len(PEOPLE)
    assert "Human Resources" in {u.name for u in UNITS}


def test_every_unit_has_an_active_head_who_works_in_it():
    for unit in UNITS:
        head = BY_KEY[unit.head]
        assert head.is_active and head.unit == unit.key, unit.key


def test_managers_go_three_levels_up_without_a_loop():
    chains = {p.key: managers_of(p.key) for p in PEOPLE}
    assert chains["engineer"] == ["eng-lead", "eng-head", "admin"]
    assert all(BY_KEY[k].is_active for k in chains["engineer"])
    assert [k for k, chain in chains.items() if not chain] == ["admin"]


def test_one_deactivated_employee_still_manages_somebody():
    assert [p.key for p in PEOPLE if not p.is_active] == ["sales-lead"]
    assert [p.key for p in PEOPLE if p.manager == "sales-lead"] == ["seller-1"]


def test_roles_exist_and_hr_holds_only_catalogue_permissions():
    default = {name for name, _, _ in DEFAULT_ROLES}
    assert HR_ROLE not in default
    assert {p.role for p in PEOPLE} == default | {HR_ROLE}
    assert set(HR_PERMISSIONS) <= set(PermissionKey.all_pairs())
    # two, so one HR person's own request can go to the other
    assert len([p for p in PEOPLE if p.role == HR_ROLE and p.unit == "hr" and p.is_active]) == 2


def test_logins_are_unique_and_not_the_ones_db_seed_makes():
    source = inspect.getsource(scripts.db_seed.callback)
    taken_emails = set(re.findall(r'email="([^"]+)"', source))
    taken_usernames = set(re.findall(r'username="([^"]+)"', source))
    assert "admin@acme.com" in taken_emails and "admin" in taken_usernames

    emails, usernames = [p.email for p in PEOPLE], [p.username for p in PEOPLE]
    assert len(set(emails)) == len(set(usernames)) == len(PEOPLE)
    assert not set(emails) & taken_emails and not set(usernames) & taken_usernames
    assert all(e == e.lower() and e.endswith("@example.com") for e in emails)


# ── writing it ───────────────────────────────────────────────────────────────

@pytest.fixture
def empty_database(monkeypatch):
    """Only the permission catalogue is there."""
    catalogue = [Permission(id=i, resource=r, action=a)
                 for i, (r, a) in enumerate(PermissionKey.all_pairs(), start=1)]

    def add_version(db, form, *, snapshot, published_by):
        version = FormVersion(form_id=form.id, number=1, snapshot=snapshot, published_by=published_by,
                              published_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
        db.add(version)
        db.flush()
        form.current_version, form.current_version_id = version, version.id
        return version

    monkeypatch.setattr(organisations_repo, "get_organisation_by_external_id", lambda db, key: None)
    monkeypatch.setattr(roles_repo, "list_permissions", lambda db: catalogue)
    monkeypatch.setattr(roles_repo, "get_role_by_name", lambda db, name, organisation_id: None)
    monkeypatch.setattr(forms_repo, "add_version", add_version)
    return catalogue


def added(db, model) -> list:
    return [o for o in db.added if isinstance(o, model)]


def test_a_first_run_writes_the_whole_organisation_in_one_commit(db, empty_database, monkeypatch):
    at_commit: list[int] = []
    commit = db.commit
    monkeypatch.setattr(db, "commit", lambda: (at_commit.append(len(db.added)), commit()))

    assert seed_leave.seed(db) is True
    # nothing is added after the only commit: the seed is saved whole or not at all
    assert at_commit == [len(db.added)]

    [org] = added(db, Organisation)
    assert (org.name, org.external_id) == ("Leave Demo", seed_leave.ORG_KEY)
    for model in (Role, Unit, Employee, Form, AuditEvent, OutboxEvent, BusinessCalendar):
        assert added(db, model) and all(o.organisation_id == org.id for o in added(db, model)), model

    units = {u.name: u for u in added(db, Unit)}
    people = {e.email: e for e in added(db, Employee)}
    roles = {r.id: r.name for r in added(db, Role)}
    assert len(units) == len(UNITS) and len(people) == len(PEOPLE)
    unit_of = {u.key: units[u.name] for u in UNITS}
    for u in UNITS:
        assert unit_of[u.key].parent_unit_id == (unit_of[u.parent].id if u.parent else None)
        assert unit_of[u.key].head_employee_id == people[BY_KEY[u.head].email].id
    for p in PEOPLE:
        employee = people[p.email]
        assert employee.manager_id == (people[BY_KEY[p.manager].email].id if p.manager else None)
        assert (employee.unit_id, roles[employee.role_id]) == (unit_of[p.unit].id, p.role)
        assert employee.is_active is p.is_active and not employee.is_platform_admin
        assert employee.password != seed_leave.PASSWORD


def test_it_has_a_business_calendar(db, empty_database):
    seed_leave.seed(db)
    [calendar] = added(db, BusinessCalendar)
    assert (calendar.timezone, calendar.weekend_days) == ("Africa/Cairo", [5, 6])
    assert (calendar.work_start, calendar.work_end) == (time(9), time(17))
    days = [date.fromisoformat(h["date"]) for h in calendar.holidays]
    assert days == sorted(set(days)) and all(d.year == 2027 and d.isoweekday() not in (5, 6) for d in days)


def test_hr_gets_its_permissions_and_is_not_a_system_role(db, empty_database):
    seed_leave.seed(db)
    [hr] = [r for r in added(db, Role) if r.name == HR_ROLE]
    pair_of = {p.id: (p.resource, p.action) for p in empty_database}
    held = [pair_of[rp.permission_id] for rp in added(db, RolePermission) if rp.role_id == hr.id]
    assert sorted(held) == sorted(HR_PERMISSIONS)
    assert hr.is_system is False
    assert not added(db, Permission)  # the catalogue is left as it is


def test_the_form_is_published_by_the_forms_service(db, empty_database):
    seed_leave.seed(db)
    [form], [version] = added(db, Form), added(db, FormVersion)
    admin = next(e for e in added(db, Employee) if e.email == BY_KEY["admin"].email)
    assert form.created_by == version.published_by == admin.id
    assert form.current_version is version and form.public_token is None
    assert [f["key"] for f in version.snapshot["fields"]] == ["leave_type", "start_date", "end_date", "reason"]
    assert [e.event_type for e in added(db, OutboxEvent)] == ["form.published"]
    assert [e.action for e in added(db, AuditEvent)] == ["form.created", "form.published"]


def test_a_second_run_adds_nothing(db, monkeypatch):
    # renamed since the first run: still found, and left alone
    org = Organisation(id=5, name="Renamed", external_id=seed_leave.ORG_KEY)
    monkeypatch.setattr(
        organisations_repo, "get_organisation_by_external_id",
        lambda db, key: org if key == org.external_id else None,
    )
    assert seed_leave.seed(db) is False
    assert db.added == [] and db.deleted == [] and db.commits == 0
    assert org.name == "Renamed"


def test_the_command_is_registered_and_lists_every_login():
    assert "db:seed-leave" in scripts.cli.commands
    text = "\n".join(seed_leave.summary())
    assert all(p.email in text for p in PEOPLE)
    assert re.search(r"leave-engineer@example\.com .*\(agent, Engineering\), managed by Lina Lead", text)
    assert text.count("deactivated") == 1
