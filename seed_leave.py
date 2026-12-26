"""The "Leave Demo" organisation: the people, units and form the leave-request
workflow is built and shown on (T3.1.2). `python scripts.py db:seed-leave`
writes it, with its business calendar (T3.6.1).
"""

from dataclasses import dataclass
from datetime import time
from typing import Optional

from sqlalchemy.orm import Session

from modules.auth.dto import EmployeePrincipal
from modules.auth.service import hash_password
from modules.calendars import repository as calendars_repository
from modules.employees import repository as employees_repository
from modules.employees.model import Employee
from modules.forms import service as forms_service
from modules.forms.dto import FormCreate
from modules.organisations import repository as organisations_repository
from modules.roles import repository as roles_repository
from modules.roles import service as roles_service
from modules.units.model import Unit

ORG_NAME = "Leave Demo"
# organisations.external_id, so a renamed organisation is still found
ORG_KEY = "leave-demo"
PASSWORD = "Password123!"

HR_ROLE = "HR"
HR_PERMISSIONS = [("employees", "read"), ("units", "read"), ("forms", "read"), ("submissions", "read")]


@dataclass(frozen=True)
class SeedUnit:
    key: str
    name: str
    type: str
    parent: Optional[str]
    head: str


@dataclass(frozen=True)
class SeedPerson:
    key: str
    first: str
    last: str
    role: str
    unit: str
    manager: Optional[str]
    is_active: bool = True

    @property
    def email(self) -> str:
        return f"leave-{self.key}@example.com"

    @property
    def username(self) -> str:
        return f"leave_{self.key.replace('-', '_')}"


# a parent comes before its sub-units
UNITS = [
    SeedUnit("company", "Leave Demo Company", "company", None, head="admin"),
    SeedUnit("hr", "Human Resources", "department", "company", head="hr-head"),
    SeedUnit("engineering", "Engineering", "department", "company", head="eng-head"),
    SeedUnit("sales", "Sales", "department", "company", head="sales-head"),
]

# a manager comes before the people they manage
PEOPLE = [
    SeedPerson("admin", "Dana", "Director", "admin", "company", None),
    SeedPerson("hr-head", "Huda", "Head", HR_ROLE, "hr", "admin"),
    SeedPerson("hr", "Omar", "Officer", HR_ROLE, "hr", "hr-head"),
    SeedPerson("eng-head", "Ehab", "Engineering", "manager", "engineering", "admin"),
    SeedPerson("eng-lead", "Lina", "Lead", "manager", "engineering", "eng-head"),
    SeedPerson("engineer", "Eman", "Engineer", "agent", "engineering", "eng-lead"),
    SeedPerson("sales-head", "Sami", "Sales", "manager", "sales", "admin"),
    # deactivated, and still Rami's manager: finding Rami's approver must fail
    SeedPerson("sales-lead", "Layla", "Left", "manager", "sales", "sales-head", is_active=False),
    SeedPerson("seller-1", "Rami", "Rep", "agent", "sales", "sales-lead"),
    SeedPerson("seller-2", "Rana", "Rep", "agent", "sales", "sales-head"),
]


def leave_form() -> FormCreate:
    """The leave request. The workflow reads its answers by these keys."""
    return FormCreate.model_validate({
        "name": "Leave request",
        "description": "Ask for time off. Your manager decides.",
        "type": "questionnaire",
        "submitter_type": ["employee"],
        "fields": [
            {
                "key": "leave_type", "question": "Leave type", "type": "single_choice",
                "options": ["Annual", "Sick", "Unpaid"], "is_required": True, "order": 0,
            },
            {"key": "start_date", "question": "Start date", "type": "date", "is_required": True, "order": 1},
            {"key": "end_date", "question": "End date", "type": "date", "is_required": True, "order": 2},
            {"key": "reason", "question": "Reason", "type": "long_text", "order": 3},
        ],
    })


CALENDAR = {
    "timezone": "Africa/Cairo",
    "weekend_days": [5, 6],
    "work_start": time(9, 0),
    "work_end": time(17, 0),
    "holidays": [
        {"date": "2027-01-07", "name": "Coptic Christmas"},
        {"date": "2027-01-25", "name": "Revolution Day"},
        {"date": "2027-10-06", "name": "Armed Forces Day"},
    ],
}


def seed(db: Session) -> bool:
    """Writes the organisation. False, with nothing written, if it is already
    there. Only create_form commits, and it runs last, so the organisation is
    saved whole or not at all."""
    if organisations_repository.get_organisation_by_external_id(db, ORG_KEY) is not None:
        return False

    org = organisations_repository.create_organisation(
        db, name=ORG_NAME, industry="Demo", external_id=ORG_KEY
    )

    roles = {r.name: r for r in roles_service.seed_default_roles(db, organisation_id=org.id)}
    # through the repository, like the default roles: roles_service.create_role commits
    hr_role = roles_repository.create_role(db, name=HR_ROLE, is_system=False, organisation_id=org.id)
    permission_ids = {(p.resource, p.action): p.id for p in roles_repository.list_permissions(db)}
    roles_repository.add_role_permissions(
        db, hr_role, permission_ids=[permission_ids[pair] for pair in HR_PERMISSIONS], updated_by=None
    )
    roles[HR_ROLE] = hr_role

    units: dict[str, Unit] = {}
    for u in UNITS:
        units[u.key] = Unit(
            name=u.name,
            type=u.type,
            organisation_id=org.id,
            parent_unit_id=units[u.parent].id if u.parent else None,
            is_active=True,
        )
        db.add(units[u.key])
        db.flush()

    password_hash = hash_password(PASSWORD)
    people: dict[str, Employee] = {}
    for p in PEOPLE:
        people[p.key] = employees_repository.create_employee(
            db,
            first_name=p.first,
            last_name=p.last,
            username=p.username,
            email=p.email,
            password_hash=password_hash,
            organisation_id=org.id,
            is_active=p.is_active,
            manager_id=people[p.manager].id if p.manager else None,
            unit_id=units[p.unit].id,
            role_id=roles[p.role].id,
        )
    for u in UNITS:
        units[u.key].head_employee_id = people[u.head].id

    calendars_repository.add(db, organisation_id=org.id, values=CALENDAR)

    admin = people["admin"]
    actor = EmployeePrincipal(
        id=admin.id, jti="db:seed-leave", organisation_id=org.id,
        role_id=admin.role_id, role="admin", is_admin=True, unit_id=admin.unit_id,
    )
    # a new form is published as version 1 when it is created
    forms_service.create_form(db, payload=leave_form(), employee=actor)
    return True


def summary() -> list[str]:
    """The logins, roles and who manages whom, as first seeded."""
    names = {p.key: f"{p.first} {p.last}" for p in PEOPLE}
    unit_names = {u.key: u.name for u in UNITS}
    lines = [f"Login credentials (password = {PASSWORD}):"]
    for p in PEOPLE:
        manager = f"managed by {names[p.manager]}" if p.manager else "no manager"
        note = "" if p.is_active else "  [deactivated: can't sign in]"
        lines.append(
            f"  {p.email:30} {names[p.key]:17} ({p.role}, {unit_names[p.unit]}), {manager}{note}"
        )
    lines.append("Unit heads:")
    lines += [f"  {u.name:20} {names[u.head]}" for u in UNITS]
    lines.append(f"Form: {leave_form().name} (published, answered by employees)")
    return lines
