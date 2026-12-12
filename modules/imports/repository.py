"""The lookups an import needs, done once per file rather than once per row.
Every query is scoped to the importing organisation, except emails and
usernames: they are sign-ins, unique across the platform."""
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from modules.customers import repository as customers_repository
from modules.employees import repository as employees_repository
from modules.employees.model import Employee
from modules.roles.model import Role, RolePermission
from modules.units import repository as units_repository


def units(db: Session, organisation_id: int):
    return units_repository.all_units(db, organisation_id=organisation_id)


def roles_by_name(db: Session, organisation_id: int) -> dict[str, Role]:
    # with their permissions: an importer who isn't an admin gives only roles
    # that hold nothing they don't
    stmt = (
        select(Role).where(Role.organisation_id == organisation_id)
        .options(selectinload(Role.role_permissions).selectinload(RolePermission.permission))
    )
    rows = db.execute(stmt).scalars().all()
    return {r.name.strip().lower(): r for r in rows}


def employees_by_emails(db: Session, emails: list[str]) -> dict[str, Employee]:
    return employees_repository.employees_by_emails(db, emails)


def employees_by_usernames(db: Session, usernames: list[str]) -> dict[str, Employee]:
    return employees_repository.employees_by_usernames(db, usernames)


def employees_by_external_ids(db: Session, organisation_id: int, external_ids: list[str]) -> dict[str, Employee]:
    return employees_repository.employees_by_external_ids(
        db, organisation_id=organisation_id, external_ids=external_ids
    )


def manager_ids(db: Session, organisation_id: int) -> dict[int, int | None]:
    """Every employee's manager in the organisation, to check reporting loops."""
    rows = db.execute(
        select(Employee.id, Employee.manager_id).where(Employee.organisation_id == organisation_id)
    ).all()
    return {i: m for i, m in rows}


def customers_by_emails(db: Session, organisation_id: int, emails: list[str]):
    return customers_repository.by_emails(db, organisation_id=organisation_id, emails=emails)


def customers_by_external_ids(db: Session, organisation_id: int, external_ids: list[str]):
    return customers_repository.by_external_ids(db, organisation_id=organisation_id, external_ids=external_ids)


def add(db: Session, obj) -> None:
    db.add(obj)
    db.flush()
