"""Who a dashboard is shared with (T4.7.5): roles, people, and units with
those under them, each to look at it or to edit it.

Sharing opens the page, and nothing more: whose responses a chart counts stays
the rule of its source, a chart on a source somebody can't see is a locked
place to them, and the dashboards permissions are needed as before. Its maker
and admins share it; those it is shared with don't share it on.

Somebody may be added only by who may read them elsewhere (a role, a person,
a unit), and is named only to them: ids can't be tried to learn who there is.
"""

from typing import Any, Iterable, Optional

from fastapi import status
from sqlalchemy.orm import Session

from common.errors import AppError
from common.fingerprint import fingerprint, wanted_by
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.employees import repository as employees_repository
from modules.roles import repository as roles_repository
from modules.units import repository as units_repository

from . import repository, service
from .dto import ShareKind, ShareRead, SharingRead, SharingUpdate
from .model import Dashboard, DashboardShare

KINDS: dict[ShareKind, str] = {"role": "roles:read", "employee": "employees:read", "unit": "units:read"}
# how many ids of a kind an audit entry holds
LOGGED = 20


def _readable(employee: EmployeePrincipal) -> list[ShareKind]:
    return [kind for kind, permission in KINDS.items() if employee.is_admin or permission in employee.permissions]


def names(db: Session, kind: ShareKind, ids: Iterable[int], employee: EmployeePrincipal) -> dict[int, str]:
    """Of those the caller may read, as the lists of each are limited."""
    if kind not in _readable(employee):
        return {}
    organisation_id = employee.organisation_id
    if kind == "role":
        return roles_repository.names_in_organisation(db, ids, organisation_id)
    if kind == "unit":
        return units_repository.names_in_organisation(db, ids, organisation_id)
    within = None if employee.is_admin else list(employee.assigned_unit_ids)
    return employees_repository.names_in_organisation(db, ids, organisation_id, unit_ids=within)


def _target(row: DashboardShare) -> tuple[ShareKind, int]:
    return next((kind, getattr(row, f"{kind}_id")) for kind in KINDS if getattr(row, f"{kind}_id") is not None)


def _state(visibility: str, shares: dict[tuple[ShareKind, int], bool]) -> dict[str, Any]:
    return {"visibility": visibility, "shares": sorted((kind, id_, edit) for (kind, id_), edit in shares.items())}


def _read(
    db: Session, row: Dashboard, shares: dict[tuple[ShareKind, int], bool], employee: EmployeePrincipal
) -> SharingRead:
    found = {kind: names(db, kind, [i for k, i in shares if k == kind], employee) for kind in KINDS}
    return SharingRead(
        visibility=row.visibility, kinds=_readable(employee), etag=fingerprint(_state(row.visibility, shares)),
        shares=[
            ShareRead(kind=kind, id=id_, name=found[kind].get(id_), can_edit=edit)
            for (kind, id_), edit in shares.items()
        ],
    )


def _own(
    db: Session, dashboard_id: int, employee: EmployeePrincipal, *, lock: bool = False
) -> tuple[Dashboard, dict[tuple[ShareKind, int], bool]]:
    row, visible = service.get_opened(db, dashboard_id, employee, lock=lock)
    if not service.allowed(row, visible, employee)["can_share"]:
        raise AppError(403, "dashboards.share_denied")
    shares = {_target(s): s.can_edit for s in repository.list_shares(db, row.id, employee.organisation_id)}
    return row, shares


def own(db: Session, dashboard_id: int, employee: EmployeePrincipal, *, lock: bool = False) -> Dashboard:
    """The dashboard, for who may share it: also its links and schedules."""
    return _own(db, dashboard_id, employee, lock=lock)[0]


def get(db: Session, dashboard_id: int, employee: EmployeePrincipal) -> SharingRead:
    return _read(db, *_own(db, dashboard_id, employee), employee)


def update(
    db: Session, dashboard_id: int, payload: SharingUpdate, employee: EmployeePrincipal, *, if_match: Optional[str]
) -> SharingRead:
    row, before = _own(db, dashboard_id, employee, lock=True)
    wanted = wanted_by(if_match)
    if wanted is None:
        raise AppError(status.HTTP_428_PRECONDITION_REQUIRED, "dashboards.if_match_required")
    if wanted != fingerprint(_state(row.visibility, before)):
        raise AppError(409, "dashboards.changed")
    after = {(s.kind, s.id): s.can_edit for s in payload.shares}
    for kind in KINDS:
        # one that is there already may be somebody the caller can't read
        added = [i for k, i in after if k == kind and (k, i) not in before]
        if added and set(added) - names(db, kind, added, employee).keys():
            # the same for one that isn't there, and one of another organisation
            raise AppError(422, "dashboards.share_unknown")
    if _state(payload.visibility, after) != _state(row.visibility, before):
        # made private again: closed to everybody but those named, so to who holds a link too
        closes = payload.visibility == "private" and (row.visibility != "private" or (bool(before) and not after))
        ended = repository.end_links(db, row.id, employee.organisation_id) if closes else 0
        row.visibility = payload.visibility
        repository.replace_shares(db, row.id, employee.organisation_id, [
            DashboardShare(
                organisation_id=employee.organisation_id, dashboard_id=row.id, can_edit=edit, **{f"{kind}_id": id_},
            )
            for (kind, id_), edit in after.items()
        ])
        audit.record(db, "dashboard.shared", entity=row, data={
            "title": row.name, "visibility": row.visibility, "shares": len(after), "editors": sum(after.values()),
            "links_ended": ended,
            **{f"{kind}_ids": sorted(i for k, i in after if k == kind)[:LOGGED] for kind in KINDS},
        })
    read = _read(db, row, after, employee)
    db.commit()
    return read
