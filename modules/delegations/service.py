"""Delegations (E4.2): for a while, somebody else gets an employee's workflow
tasks, of every workflow or of some.

Each employee sets and ends their own, and an admin anybody's in their own
organisation. The delegate has to be somebody the caller may find by name
anyway, and hears of it: until it is over, the tasks that open are theirs,
with the responses they are about (workflows/approvals.py says which are not).
Being the delegate gives nothing else, and they can't end it or pass it on.
"""

from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from common.dto import Page
from common.errors import AppError
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.calendars import service as calendars_service
from modules.employees import repository as employees_repository
from modules.notifications import service as notifications
from modules.shared.lookup import scope
from modules.workflow_tasks import repository as tasks_repository
from modules.workflows import repository as workflows_repository

from . import repository
from .dto import DelegationCreate, DelegationRead, NamedRef
from .model import TaskDelegation

# how long one may be, and how far ahead it may begin
MAX_LENGTH = timedelta(days=366)
READ_WORKFLOWS = "workflows:read"
PAGE = "/tasks/delegation"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _is_admin(caller: EmployeePrincipal) -> bool:
    return caller.is_admin or caller.is_platform_admin


# --- reading ---------------------------------------------------------------------


def _status(delegation: TaskDelegation, now: datetime) -> str:
    if delegation.ended_at is not None or delegation.ends_at <= now:
        return "ended"
    return "scheduled" if delegation.starts_at > now else "active"


def _read_all(db: Session, found: list[TaskDelegation], caller: EmployeePrincipal) -> list[DelegationRead]:
    now, organisation_id = _now(), caller.organisation_id
    people = employees_repository.names_in_organisation(
        db, {i for d in found for i in (d.employee_id, d.delegate_id, d.created_by) if i is not None}, organisation_id
    )
    workflows = workflows_repository.names_in_organisation(
        db, {i for d in found for i in d.workflow_ids or []}, organisation_id
    )
    return [
        DelegationRead(
            id=d.id, employee=NamedRef(id=d.employee_id, name=people.get(d.employee_id)),
            delegate=NamedRef(id=d.delegate_id, name=people.get(d.delegate_id)), starts_at=d.starts_at,
            ends_at=d.ends_at, ended_at=d.ended_at, status=_status(d, now),
            workflows=(
                [NamedRef(id=i, name=workflows.get(i)) for i in d.workflow_ids] if d.workflow_ids is not None else None
            ),
            created_by=NamedRef(id=d.created_by, name=people.get(d.created_by)) if d.created_by is not None else None,
            can_end=_status(d, now) != "ended" and (d.employee_id == caller.id or _is_admin(caller)),
        )
        for d in found
    ]


def list_delegations(
    db: Session, caller: EmployeePrincipal, *, everyone: bool, ended: bool, limit: int, offset: int
) -> Page[DelegationRead]:
    if everyone and not _is_admin(caller):
        raise AppError(403, "delegations.admin_only")
    found, total = repository.list_delegations(
        db, caller.organisation_id, employee_id=None if everyone else caller.id, ended=ended, now=_now(), limit=limit,
        offset=offset,
    )
    return Page(items=_read_all(db, found, caller), total=total, limit=limit, offset=offset)


def _whose(db: Session, caller: EmployeePrincipal, employee_id: Optional[int]) -> int:
    """Whose delegation it is about: somebody else's only for an admin, and
    then an active employee of the organisation."""
    if employee_id is None or employee_id == caller.id:
        return caller.id
    if not _is_admin(caller):
        raise AppError(403, "delegations.admin_only")
    if not employees_repository.active_ids_in_organisation(db, [employee_id], caller.organisation_id):
        raise AppError(422, "delegations.employee_invalid")
    return employee_id


def _choices(db: Session, caller: EmployeePrincipal) -> dict[int, str]:
    """The workflows the caller may choose from, by id: the names of the
    others aren't told to who only answers their own tasks."""
    if _is_admin(caller) or READ_WORKFLOWS in caller.permissions:
        return workflows_repository.published_names(db, caller.organisation_id)
    return tasks_repository.workflows_that_asked(db, caller.id, caller.organisation_id)


def list_workflows(db: Session, caller: EmployeePrincipal, *, employee_id: Optional[int]) -> list[NamedRef]:
    _whose(db, caller, employee_id)
    found = _choices(db, caller)
    return [NamedRef(id=i, name=name) for i, name in sorted(found.items(), key=lambda item: (item[1].lower(), item[0]))]


# --- changing --------------------------------------------------------------------


def _times(payload: DelegationCreate, now: datetime) -> tuple[datetime, datetime]:
    starts_at = payload.starts_at if payload.starts_at is not None and payload.starts_at > now else now
    if payload.ends_at <= starts_at:
        raise AppError(422, "delegations.ends_too_early")
    if starts_at - now > MAX_LENGTH:
        raise AppError(422, "delegations.starts_too_late")
    if payload.ends_at - starts_at > MAX_LENGTH:
        raise AppError(422, "delegations.too_long")
    return starts_at, payload.ends_at


def _ensure_delegate(db: Session, caller: EmployeePrincipal, employee_id: int, delegate_id: int) -> None:
    """As when a task is given to somebody (workflow_tasks.service.reassign):
    one answer, whatever is wrong with them. To themselves only the
    organisation's admin gives somebody's tasks: they open responses, which a
    platform admin can't all read."""
    if (
        delegate_id == employee_id
        or (delegate_id == caller.id and not caller.is_admin)
        or not employees_repository.names_in_organisation(
            db, [delegate_id], caller.organisation_id, unit_ids=scope.employee_units(caller)
        )
        or not employees_repository.active_ids_in_organisation(db, [delegate_id], caller.organisation_id)
    ):
        raise AppError(422, "delegations.delegate_invalid")


def _meet(one: Optional[Iterable[int]], other: Optional[Iterable[int]]) -> bool:
    """Some workflow is in both scopes; None is all of them."""
    return one is None or other is None or not set(one).isdisjoint(other)


def _tell(db: Session, delegation: TaskDelegation, caller: EmployeePrincipal) -> None:
    """The delegate, and the employee when an admin set it for them."""
    people = {delegation.employee_id, delegation.delegate_id}
    names = employees_repository.names_in_organisation(db, people, delegation.organisation_id)
    zone = ZoneInfo(calendars_service.for_organisation(db, delegation.organisation_id).timezone)
    params = {
        "employee": names.get(delegation.employee_id), "delegate": names.get(delegation.delegate_id),
        "from": delegation.starts_at.astimezone(zone).strftime("%Y-%m-%d %H:%M"),
        "until": delegation.ends_at.astimezone(zone).strftime("%Y-%m-%d %H:%M"),
    }
    told = [(delegation.delegate_id, "delegation.received")]
    if delegation.employee_id != caller.id:
        told.append((delegation.employee_id, "delegation.set_for_you"))
    for employee_id, template in told:
        notifications.notify(
            db, organisation_id=delegation.organisation_id, recipient_ids=[employee_id], template=template,
            params=params, link=PAGE, channels=["in_app", "email"],
        )


def _record(db: Session, action: str, delegation: TaskDelegation) -> None:
    audit.record(
        db, action, entity_type="task_delegation", entity_id=delegation.id,
        organisation_id=delegation.organisation_id, data={
            "employee_id": delegation.employee_id, "delegate_id": delegation.delegate_id,
            "starts_at": delegation.starts_at, "ends_at": delegation.ends_at, "workflow_ids": delegation.workflow_ids,
        },
    )


def create(db: Session, payload: DelegationCreate, caller: EmployeePrincipal) -> DelegationRead:
    employee_id, now = _whose(db, caller, payload.employee_id), _now()
    starts_at, ends_at = _times(payload, now)
    _ensure_delegate(db, caller, employee_id, payload.delegate_id)
    workflow_ids = sorted(payload.workflow_ids) if payload.workflow_ids is not None else None
    if workflow_ids is not None:
        if len(set(workflow_ids)) != len(workflow_ids) or not set(workflow_ids) <= set(_choices(db, caller)):
            raise AppError(422, "delegations.workflows_invalid")
    repository.lock_employee(db, employee_id, caller.organisation_id)
    others = repository.at_the_same_time(db, employee_id, caller.organisation_id, starts_at=starts_at, ends_at=ends_at)
    if any(_meet(workflow_ids, other.workflow_ids) for other in others):
        raise AppError(409, "delegations.overlaps")
    delegation = repository.add(db, TaskDelegation(
        organisation_id=caller.organisation_id, employee_id=employee_id, delegate_id=payload.delegate_id,
        starts_at=starts_at, ends_at=ends_at, workflow_ids=workflow_ids, created_by=caller.id,
    ))
    _record(db, "delegation.created", delegation)
    _tell(db, delegation, caller)
    [read] = _read_all(db, [delegation], caller)
    db.commit()
    return read


def end(db: Session, delegation_id: int, caller: EmployeePrincipal) -> DelegationRead:
    """Ends it now, for the employee or an admin. One that is over stays as it is."""
    delegation = repository.get(db, delegation_id, caller.organisation_id, lock=True)
    may_end = delegation is not None and (delegation.employee_id == caller.id or _is_admin(caller))
    if delegation is None or not (may_end or delegation.delegate_id == caller.id):
        raise AppError(404, "delegations.not_found")
    if not may_end:
        raise AppError(403, "delegations.not_yours_to_end")
    if _status(delegation, _now()) != "ended":
        delegation.ended_at = _now()
        _record(db, "delegation.ended", delegation)
        db.flush()
    [read] = _read_all(db, [delegation], caller)
    db.commit()
    return read
