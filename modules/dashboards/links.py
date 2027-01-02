"""Links that open a dashboard until they expire (T4.9.3).

A link is for colleagues: it takes signing in to the same organisation and
dashboards:read. It stands in for one thing only, that the dashboard is shared
with whoever opens it: what its charts count is worked out for them, as ever
(service.py), and a source they can't see is a locked place. It gives no right
to edit, share or delete.

It holds the id of its row, signed: the row says whether it still works, so a
link can be taken back. It works only while who made it may still share the
dashboard, and making the dashboard private again ends its links (sharing.py).
One that is forged, over, taken back, or another organisation's gives the same
404.
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from common.errors import AppError
from common.services import signing
from config import FormsEnv
from modules.audit import service as audit
from modules.auth import service as auth
from modules.auth.dto import EmployeePrincipal

from . import repository, service, sharing
from .dto import DashboardRead, LinkCreate, LinkList, LinkRead
from .model import Dashboard, DashboardLink

PURPOSE = "dashboard.link"
MOST = 20


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _token(row: DashboardLink) -> str:
    return signing.sign(
        {"l": row.id, "o": row.organisation_id}, purpose=PURPOSE, secret=FormsEnv.FORM_LINK_SECRET,
        expires_at=int(row.expires_at.timestamp()),
    )


def _stands(db: Session, row: Dashboard, maker_id: int) -> bool:
    """Whether its maker may still share the dashboard, as they are now."""
    maker = auth.principal_of(db, maker_id, row.organisation_id)
    return maker is not None and service.may_share(db, row, maker)


def _read(row: DashboardLink, employee: EmployeePrincipal, *, works: bool = True) -> LinkRead:
    return LinkRead(
        id=row.id, token=_token(row), expires_at=row.expires_at, created_at=row.created_at,
        created_by_me=row.created_by == employee.id, works=works,
    )


def list_links(db: Session, dashboard_id: int, employee: EmployeePrincipal) -> LinkList:
    row = sharing.own(db, dashboard_id, employee)
    links = repository.list_links(db, row.id, employee.organisation_id, now=_now())
    stands = {maker_id: _stands(db, row, maker_id) for maker_id in {link.created_by for link in links}}
    return LinkList(items=[_read(link, employee, works=stands[link.created_by]) for link in links])


def create(db: Session, dashboard_id: int, payload: LinkCreate, employee: EmployeePrincipal) -> LinkRead:
    row = sharing.own(db, dashboard_id, employee, lock=True)
    if len(repository.list_links(db, row.id, employee.organisation_id, now=_now())) >= MOST:
        raise AppError(409, "dashboards.links_full", limit=MOST)
    link = repository.add(db, DashboardLink(
        organisation_id=employee.organisation_id, dashboard_id=row.id, created_by=employee.id,
        expires_at=(_now() + timedelta(days=payload.days)).replace(microsecond=0),
    ))
    db.refresh(link)
    audit.record(db, "dashboard.link_created", entity=row, data={
        "title": row.name, "link_id": link.id, "expires_at": link.expires_at.isoformat(),
    })
    read = _read(link, employee)
    db.commit()
    return read


def revoke(db: Session, dashboard_id: int, link_id: int, employee: EmployeePrincipal) -> None:
    row = sharing.own(db, dashboard_id, employee, lock=True)
    link = repository.get_link(db, link_id, employee.organisation_id)
    if link is None or link.dashboard_id != row.id:
        raise AppError(404, "dashboards.link_not_found")
    audit.record(db, "dashboard.link_revoked", entity=row, data={"title": row.name, "link_id": link.id})
    repository.delete(db, link)
    db.commit()


def open_link(db: Session, token: str, employee: EmployeePrincipal) -> DashboardRead:
    said = signing.verify(token, purpose=PURPOSE, secret=FormsEnv.FORM_LINK_SECRET)
    if said is not None and said.get("o") == employee.organisation_id:
        link = repository.get_link(db, said["l"], employee.organisation_id)
        if link is not None and link.expires_at > _now():
            row = repository.get_dashboard(db, link.dashboard_id, employee.organisation_id)
            if row is not None and _stands(db, row, link.created_by):
                return service.read_only(db, row, employee)
    raise AppError(404, "dashboards.link_not_found")
