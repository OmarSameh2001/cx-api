from typing import Iterable, Optional

from sqlalchemy import Row, and_, func, literal, or_, select
from sqlalchemy.orm import Session, joinedload

from .model import Employee


def get_employee(db: Session, employee_id: int) -> Optional[Employee]:
    return db.get(Employee, employee_id)


def get_employee_by_email(db: Session, email: str) -> Optional[Employee]:
    """An employee with this email, ignoring case: "Ali@x.com" and
    "ali@x.com" are the same person, so one can't be added beside the other."""
    return db.execute(
        select(Employee).where(func.lower(Employee.email) == email.strip().lower()).limit(1)
    ).scalars().first()


def get_employee_by_username(db: Session, username: str) -> Optional[Employee]:
    return db.execute(
        select(Employee).where(Employee.username == username)
    ).scalar_one_or_none()


def get_employee_by_external_id(db: Session, external_id: str, organisation_id: int) -> Optional[Employee]:
    """External ids are unique per organisation, so only its own are looked at."""
    return db.execute(
        select(Employee).where(
            Employee.external_id == external_id, Employee.organisation_id == organisation_id
        )
    ).scalar_one_or_none()


def employees_by_emails(db: Session, emails: list[str]) -> dict[str, Employee]:
    """Employees with these emails (lowercased keys), in any organisation:
    an email is a sign-in, so it is unique across the platform."""
    wanted = sorted({e.strip().lower() for e in emails if e})
    if not wanted:
        return {}
    rows = db.execute(select(Employee).where(func.lower(Employee.email).in_(wanted))).scalars().all()
    return {r.email.lower(): r for r in rows}


def employees_by_usernames(db: Session, usernames: list[str]) -> dict[str, Employee]:
    wanted = sorted({u for u in usernames if u})
    if not wanted:
        return {}
    rows = db.execute(select(Employee).where(Employee.username.in_(wanted))).scalars().all()
    return {r.username: r for r in rows}


def employees_by_external_ids(db: Session, *, organisation_id: int, external_ids: list[str]) -> dict[str, Employee]:
    wanted = sorted({x for x in external_ids if x})
    if not wanted:
        return {}
    rows = db.execute(
        select(Employee).where(Employee.organisation_id == organisation_id, Employee.external_id.in_(wanted))
    ).scalars().all()
    return {r.external_id: r for r in rows}


# deeper than any real organisation; also ends the walk if managers form a loop
MAX_CHAIN_DEPTH = 50


def management_chain_ids(db: Session, employee_id: int, organisation_id: int) -> list[int]:
    """The employee's manager, their manager and so on up, nearest first.
    Stays inside the organisation and stops at a loop."""
    base = (
        select(Employee.manager_id.label("id"), literal(1).label("depth"))
        .where(Employee.id == employee_id, Employee.organisation_id == organisation_id)
        .cte(name="chain", recursive=True)
    )
    chain = base.union_all(
        select(Employee.manager_id, base.c.depth + 1)
        .join(base, Employee.id == base.c.id)
        .where(Employee.organisation_id == organisation_id, base.c.depth < MAX_CHAIN_DEPTH)
    )
    rows = db.execute(
        select(chain.c.id).where(chain.c.id.is_not(None)).order_by(chain.c.depth)
    ).scalars().all()
    seen: list[int] = []
    for manager_id in rows:
        if manager_id in seen or manager_id == employee_id:
            break  # a loop: everything after repeats
        seen.append(manager_id)
    return seen


def get_employees_in_organisation(db: Session, ids: list[int], organisation_id: int) -> list[Employee]:
    if not ids:
        return []
    rows = db.execute(
        select(Employee)
        .options(joinedload(Employee.unit))
        .where(Employee.id.in_(ids), Employee.organisation_id == organisation_id)
    ).scalars().all()
    by_id = {r.id: r for r in rows}
    return [by_id[i] for i in ids if i in by_id]


def names_in_organisation(
    db: Session, ids: Iterable[int], organisation_id: int, *, unit_ids: Optional[list[int]] = None
) -> dict[int, str]:
    """The names of those among these employees that the organisation has,
    deactivated ones too; with `unit_ids`, only of those in one of these units."""
    wanted = list(ids)
    if not wanted or unit_ids == []:
        return {}
    stmt = select(Employee.id, Employee.first_name, Employee.last_name).where(
        Employee.id.in_(wanted), Employee.organisation_id == organisation_id
    )
    if unit_ids is not None:
        stmt = stmt.where(Employee.unit_id.in_(unit_ids))
    return {row.id: f"{row.first_name} {row.last_name}".strip() for row in db.execute(stmt).all()}


def active_platform_admins(db: Session) -> list[Row]:
    """Where to write to whoever runs the platform, and in which language, as
    (email, preferred_locale). They can be of any organisation: the caller
    passes a system session."""
    stmt = select(Employee.email, Employee.preferred_locale).where(
        Employee.is_platform_admin.is_(True), Employee.is_active.is_(True)
    )
    return list(db.execute(stmt.order_by(Employee.id)).all())


def direct_reports(db: Session, manager_id: int, organisation_id: int) -> list[Employee]:
    return list(db.execute(
        select(Employee)
        .options(joinedload(Employee.unit))
        .where(Employee.manager_id == manager_id, Employee.organisation_id == organisation_id)
        .order_by(Employee.first_name, Employee.last_name)
    ).scalars().all())


def list_employees(
    db: Session,
    *,
    organisation_id: int,
    unit_ids: list[int] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[Employee]:
    """`unit_ids`: only employees of these units (none: nobody); None: the
    whole organisation (the service passes it for admins only)."""
    stmt = select(Employee).where(Employee.organisation_id == organisation_id)
    if unit_ids is not None:
        if not unit_ids:
            return []
        stmt = stmt.where(Employee.unit_id.in_(unit_ids))
    stmt = (
        stmt.options(joinedload(Employee.role), joinedload(Employee.unit), joinedload(Employee.manager))
        .order_by(Employee.last_name, Employee.first_name)
        .limit(limit)
        .offset(offset)
    )
    return list(db.execute(stmt).scalars().all())


def count_employees(
    db: Session,
    *,
    organisation_id: int,
    unit_ids: list[int] | None = None,
) -> int:
    stmt = select(func.count()).select_from(Employee).where(Employee.organisation_id == organisation_id)
    if unit_ids is not None:
        if not unit_ids:
            return 0
        stmt = stmt.where(Employee.unit_id.in_(unit_ids))
    return db.execute(stmt).scalar_one()


def create_employee(
    db: Session,
    *,
    first_name: str,
    last_name: str,
    username: str,
    email: str,
    password_hash: str,
    organisation_id: int,
    is_active: bool = True,
    external_id: Optional[str] = None,
    phone: Optional[str] = None,
    dob=None,
    gender: Optional[str] = None,
    manager_id: Optional[int] = None,
    unit_id: Optional[int] = None,
    role_id: Optional[int] = None,
    assigned_units: Optional[list[int]] = None,
) -> Employee:
    employee = Employee(
        first_name=first_name,
        last_name=last_name,
        username=username,
        email=email,
        password=password_hash,
        organisation_id=organisation_id,
        is_active=is_active,
        external_id=external_id,
        phone=phone,
        dob=dob,
        gender=gender,
        manager_id=manager_id,
        unit_id=unit_id,
        role_id=role_id,
        assigned_units=assigned_units or [],
    )
    db.add(employee)
    db.flush()
    return employee


def update_employee(db: Session, employee: Employee, *, data: dict) -> Employee:
    for key, value in data.items():
        setattr(employee, key, value)
    db.flush()
    return employee


def delete_employee(db: Session, employee: Employee) -> None:
    """Nothing says afterwards that a delegate had some of their tasks, so
    those are taken from the delegate with them."""
    from modules.workflow_tasks import repository as tasks_repository

    tasks_repository.leave_delegates(db, employee.id, employee.organisation_id)
    db.delete(employee)


def ids_in_organisation(db: Session, *, organisation_id: int, employee_ids) -> set[int]:
    """Which of these employee ids belong to the organisation."""
    ids = list(employee_ids or [])
    if not ids:
        return set()
    rows = db.execute(
        select(Employee.id).where(Employee.organisation_id == organisation_id, Employee.id.in_(ids))
    ).scalars().all()
    return set(rows)


def active_ids_with_role(db: Session, *, role_id: int, unit_id: int, organisation_id: int) -> list[int]:
    """The active employees of a unit who hold a role."""
    stmt = select(Employee.id).where(
        Employee.role_id == role_id, Employee.unit_id == unit_id, Employee.organisation_id == organisation_id,
        Employee.is_active.is_(True),
    ).order_by(Employee.id)
    return list(db.execute(stmt).scalars().all())


def active_ids_in_organisation(db: Session, employee_ids: list[int], organisation_id: int) -> set[int]:
    """Which of these employees belong to the organisation and aren't deactivated."""
    if not employee_ids:
        return set()
    stmt = select(Employee.id).where(
        Employee.id.in_(employee_ids), Employee.organisation_id == organisation_id, Employee.is_active.is_(True),
    )
    return set(db.execute(stmt).scalars().all())


def ids_who_mend_workflows(db: Session, organisation_id: int, *, published_by: Optional[int]) -> list[int]:
    """The organisation's active admins, and this employee if they are active
    and may read workflows."""
    from modules.roles.model import Permission, Role, RolePermission

    reads = (
        select(RolePermission.role_id)
        .join(Permission, Permission.id == RolePermission.permission_id)
        .where(RolePermission.role_id == Role.id, Permission.resource == "workflows", Permission.action == "read")
        .correlate(Role)
    )
    stmt = (
        select(Employee.id)
        .join(Role, Role.id == Employee.role_id)
        .where(
            Employee.organisation_id == organisation_id, Employee.is_active.is_(True),
            or_(Role.is_system.is_(True), and_(Employee.id == published_by, reads.exists())),
        )
        .order_by(Employee.id)
    )
    return list(db.execute(stmt).scalars().all())


def count_open_tasks(db: Session, employee: Employee) -> int:
    """Unfinished workflow tasks that wait for this employee: given to them by
    name, or for anyone with their role in their unit while nobody else active
    who could do it holds it there: not who the response is about, nor who sent
    it when it is to be approved. On an anonymous response, one whose name would
    say who sent it isn't counted, as no page names them there either, and a
    colleague who sent it counts like any other: the number would tell of the
    sender."""
    from modules.audit.repository import _somebody_elses
    from modules.submissions.model import Submission
    from modules.submissions.repository import sender_may_be_told
    from modules.workflow_tasks.model import WorkflowTask
    from modules.workflow_tasks.repository import UNFINISHED
    from modules.workflows.model import WorkflowInstance

    of_task = (
        select(WorkflowInstance.id)
        .join(Submission, Submission.id == WorkflowInstance.submission_id)
        .where(WorkflowInstance.id == WorkflowTask.instance_id)
        .correlate(WorkflowTask, Employee)
    )
    theirs = WorkflowTask.assignee_id == employee.id
    if employee.is_active and employee.role_id is not None and employee.unit_id is not None:
        others = select(Employee.id).where(
            Employee.organisation_id == employee.organisation_id, Employee.role_id == employee.role_id,
            Employee.unit_id == employee.unit_id, Employee.is_active.is_(True), Employee.id != employee.id,
            ~of_task.where(or_(
                Submission.subject_employee_id == Employee.id,
                and_(WorkflowTask.kind == "approval", WorkflowInstance.requester_id == Employee.id, sender_may_be_told()),
            )).exists(),
        ).correlate(WorkflowTask)
        theirs = or_(theirs, and_(
            WorkflowTask.assignee_id.is_(None), WorkflowTask.role_id == employee.role_id,
            WorkflowTask.unit_id == employee.unit_id, ~others.exists(),
        ))
    sender_known = of_task.where(sender_may_be_told()).exists()
    stmt = select(func.count()).select_from(WorkflowTask).where(
        WorkflowTask.organisation_id == employee.organisation_id, WorkflowTask.status.in_(UNFINISHED), theirs,
        or_(sender_known, _somebody_elses()),
    )
    return db.execute(stmt).scalar_one()
