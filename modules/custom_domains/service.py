"""An organisation's own domains for its respondent pages (E2.10, T2.10.17).

Its admin adds a domain (forms.acme.com); it goes on the cx-front project on
Vercel, and the admin is shown the DNS records to add. Once Vercel finds
them, the domain is verified and serves cx-front's respondent pages, and
only that organisation's forms open on it: another organisation's form is a
404 there (see organisation_for_origin). A domain belongs to one
organisation; another organisation's domain is a 404, never a 403. Changes
go to the audit log.
"""

import time
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.errors import AppError
from common.services import domains as provider
from config import DomainsEnv as Env
from db import system_session
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal

from . import repository
from .dto import CustomDomainCreate
from .model import CustomDomain


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_admin(employee: EmployeePrincipal) -> None:
    # the organisation's own address: its admin's, like its name and logo
    if not employee.is_admin:
        raise AppError(403, "custom_domains.admin_only")


def _unavailable() -> AppError:
    return AppError(503, "custom_domains.unavailable")


def list_domains(db: Session, employee: EmployeePrincipal) -> list[CustomDomain]:
    return repository.list_domains(db, employee.organisation_id)


def get_domain(db: Session, domain_id: int, organisation_id: int) -> CustomDomain:
    row = repository.get_domain(db, domain_id)
    if row is None or row.organisation_id != organisation_id:
        raise AppError(404, "custom_domains.not_found")
    return row


def _not_ours(hostname: str) -> None:
    if hostname in Env.APP_HOSTS or hostname.endswith(".vercel.app") or hostname == "localhost" \
            or hostname.endswith(".localhost"):
        raise AppError(422, "custom_domains.reserved", hostname=hostname)


def add_domain(db: Session, payload: CustomDomainCreate, employee: EmployeePrincipal) -> CustomDomain:
    _ensure_admin(employee)
    hostname = payload.hostname
    _not_ours(hostname)
    if not provider.enabled():
        raise _unavailable()
    # another organisation's domain counts too, so this looks at them all
    with system_session() as system_db:
        taken = repository.get_by_hostname(system_db, hostname) is not None
    if taken:
        raise AppError(409, "custom_domains.taken", hostname=hostname)
    if repository.count_domains(db, employee.organisation_id) >= Env.MAX_DOMAINS_PER_ORGANISATION:
        raise AppError(409, "custom_domains.too_many", limit=Env.MAX_DOMAINS_PER_ORGANISATION)
    try:
        state = provider.add(hostname)
    except provider.DomainTaken:
        raise AppError(409, "custom_domains.taken", hostname=hostname)
    except provider.DomainsUnavailable:
        raise _unavailable()
    now = _now()
    row = CustomDomain(
        organisation_id=employee.organisation_id, hostname=hostname, created_by=employee.id,
        status="verified" if state.verified else "pending", records=state.records,
        checked_at=now, verified_at=now if state.verified else None,
    )
    try:
        repository.add(db, row)
        audit.record(db, "custom_domain.added", entity_type="custom_domain", entity_id=row.id,
                     organisation_id=employee.organisation_id, data={"hostname": hostname})
        db.commit()
    except IntegrityError:
        # added by another organisation at the same moment
        db.rollback()
        raise AppError(409, "custom_domains.taken", hostname=hostname)
    forget_hosts()
    return row


def check_domain(db: Session, domain_id: int, employee: EmployeePrincipal) -> CustomDomain:
    """Asks Vercel to look at the domain's DNS again."""
    _ensure_admin(employee)
    row = get_domain(db, domain_id, employee.organisation_id)
    try:
        state = provider.check(row.hostname)
    except provider.DomainsUnavailable:
        raise _unavailable()
    was = row.status
    row.status = "verified" if state.verified else "pending"
    row.records = state.records
    row.checked_at = _now()
    if row.status == "verified" and was != "verified":
        row.verified_at = row.checked_at
    if row.status != was:
        audit.record(db, "custom_domain.status_changed", entity_type="custom_domain", entity_id=row.id,
                     organisation_id=row.organisation_id, changes={"status": [was, row.status]},
                     data={"hostname": row.hostname})
    db.commit()
    forget_hosts()
    return row


def remove_domain(db: Session, domain_id: int, employee: EmployeePrincipal) -> None:
    _ensure_admin(employee)
    row = get_domain(db, domain_id, employee.organisation_id)
    if provider.enabled():
        try:
            provider.remove(row.hostname)
        except provider.DomainsUnavailable:
            raise _unavailable()
    audit.record(db, "custom_domain.removed", entity_type="custom_domain", entity_id=row.id,
                 organisation_id=row.organisation_id, data={"hostname": row.hostname})
    repository.delete(db, row)
    db.commit()
    forget_hosts()


# --- which organisation a respondent page is on ----------------------------------

_HOSTS_TTL_SECONDS = 60
_hosts: dict[str, int] = {}
_hosts_at = 0.0


def forget_hosts() -> None:
    global _hosts_at
    _hosts_at = 0.0


def verified_hosts(db: Session) -> dict[str, int]:
    """hostname -> organisation id of every verified domain, read at most
    once a minute per process."""
    global _hosts, _hosts_at
    if time.monotonic() - _hosts_at > _HOSTS_TTL_SECONDS:
        _hosts = repository.verified_hosts(db)
        _hosts_at = time.monotonic()
    return _hosts


def public_origin(db: Session, organisation_id: int) -> Optional[str]:
    """https://forms.acme.com when the organisation has a verified domain, for
    the links it emails; None means the app's own address."""
    host = repository.first_verified(db, organisation_id)
    return f"https://{host}" if host else None


def host_of(origin: Optional[str]) -> Optional[str]:
    if not origin:
        return None
    try:
        return (urlparse(origin).hostname or "").lower() or None
    except ValueError:
        return None


def organisation_for_origin(db: Session, origin: Optional[str]) -> Optional[int]:
    """The organisation whose verified domain the browser is on (its Origin
    header), or None on the app's own domain (or without a browser)."""
    host = host_of(origin)
    if host is None or host in Env.APP_HOSTS:
        return None
    return verified_hosts(db).get(host)


def ensure_form_on_its_domain(db: Session, origin: Optional[str], form_organisation_id: int) -> None:
    """On an organisation's own domain only its forms open: another's is a
    404 there, as if it didn't exist."""
    owner = organisation_for_origin(db, origin)
    if owner is not None and owner != form_organisation_id:
        raise AppError(404, "forms.not_found")
