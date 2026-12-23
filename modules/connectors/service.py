"""Connectors to outside systems (E2.10, T2.10.20).

An organisation's admin links the organisation to an outside system (Odoo
first) with its address and a credential. The credential is stored encrypted
(common.services.secrets), sealed to its organisation and row, and no
endpoint returns it, only a masked hint. Each finished customer response of a
form the connection covers is queued once (a connector_links row, made by the
outbox handler in handlers.py) and sent by the `connectors.deliver` job: the
provider (modules/connectors/providers) finds or creates the customer's
contact, posts a note on it and, below a score, opens a lead. A transient
failure is retried with backoff; a refused login is not.

The organisation always comes from the token. Another organisation's
connection or link is a 404. Responses without a customer (employees,
anonymous forms) are never sent. Changes go to the audit log.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlsplit

from loguru import logger
from pydantic import ValidationError
from sqlalchemy.orm import Session

from common.db_scope import organisation_scope
from common.errors import AppError
from common.services import safe_http, secrets
from config import ConnectorsEnv as Env
from config import NotificationsEnv
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.submissions import repository as submissions_repository

from modules.subscriptions import policy as subscription_policy

from . import providers, repository
from .dto import (
    ConnectionCheck,
    ConnectionCreate,
    ConnectionRead,
    ConnectionUpdate,
    FieldInfo,
    LinkCounts,
    LinkRead,
    ProviderInfo,
)
from .model import Connection, ConnectorLink
from .providers.base import ConnectionInfo, Provider, ProviderError, ResponseSummary


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _context(connection: Connection) -> str:
    return f"connection:{connection.organisation_id}:{connection.id}"


# --- reading ------------------------------------------------------------------------------


def provider_infos() -> list[ProviderInfo]:
    return [
        ProviderInfo(key=p.key, label=p.label, fields=[
            FieldInfo(name=f.name, kind=f.kind, required=f.required, default=f.default) for f in p.fields
        ])
        for p in providers.all_providers()
    ]


def _read(row: Connection, counts: Optional[dict[str, int]] = None) -> ConnectionRead:
    return ConnectionRead(
        id=row.id, provider=row.provider, name=row.name, url=row.base_url, config=row.config or {},
        form_ids=row.form_ids, enabled=row.enabled, secret_masked=secrets.mask(row.secret_hint),
        last_check_at=row.last_check_at, last_check_ok=row.last_check_ok, last_check_error=row.last_check_error,
        created_at=row.created_at, counts=LinkCounts(**(counts or {})),
    )


def list_connections(db: Session, employee: EmployeePrincipal) -> list[ConnectionRead]:
    counts = repository.counts_by_connection(db, employee.organisation_id)
    return [_read(r, counts.get(r.id)) for r in repository.list_connections(db, employee.organisation_id)]


def get_connection(db: Session, connection_id: int, organisation_id: int) -> Connection:
    row = repository.get_connection(db, connection_id)
    if row is None or row.organisation_id != organisation_id:
        raise AppError(404, "connectors.not_found")
    return row


# --- checking input -----------------------------------------------------------------------


def _provider(key: str) -> Provider:
    provider = providers.get(key)
    if provider is None:
        raise AppError(422, "connectors.unknown_provider", provider=key)
    return provider


def _config(provider: Provider, raw: dict[str, Any]) -> dict[str, Any]:
    try:
        return provider.config_model.model_validate(raw).model_dump(mode="json")
    except ValidationError as exc:
        fields = ", ".join(sorted({str(e["loc"][0]) if e["loc"] else "config" for e in exc.errors()}))
        raise AppError(422, "connectors.config_invalid", fields=fields)


def _url(raw: str) -> str:
    url = raw.strip().rstrip("/")
    try:
        safe_http.check_url(url)
    except safe_http.UnsafeUrl as exc:
        raise AppError(422, f"connectors.url_{exc.code}")
    return url


def _host(url: str) -> str:
    return (urlsplit(url).netloc or "").lower()


def _forms(db: Session, organisation_id: int, form_ids: Optional[list[int]]) -> Optional[list[int]]:
    if form_ids is None:
        return None
    wanted = sorted(set(form_ids))
    if repository.forms_in_organisation(db, organisation_id, wanted) != set(wanted):
        raise AppError(404, "connectors.form_not_found")
    return wanted


def _seal(row: Connection, secret: str) -> None:
    try:
        row.secret_encrypted = secrets.encrypt(secret, context=_context(row))
    except secrets.SecretsUnavailable:
        raise AppError(503, "connectors.unavailable")
    row.secret_hint = secrets.hint(secret)


# --- changing -----------------------------------------------------------------------------


def create_connection(db: Session, payload: ConnectionCreate, employee: EmployeePrincipal) -> ConnectionRead:
    if not secrets.enabled():
        raise AppError(503, "connectors.unavailable")
    provider = _provider(payload.provider)
    if repository.count_connections(db, employee.organisation_id) >= Env.CONNECTORS_MAX_PER_ORGANISATION:
        raise AppError(409, "connectors.too_many", limit=Env.CONNECTORS_MAX_PER_ORGANISATION)
    row = Connection(
        organisation_id=employee.organisation_id, provider=provider.key, name=payload.name,
        base_url=_url(payload.url), config=_config(provider, payload.config),
        form_ids=_forms(db, employee.organisation_id, payload.form_ids), enabled=payload.enabled,
        secret_encrypted="", secret_hint="", created_by=employee.id,
    )
    repository.add(db, row)
    _seal(row, payload.secret)
    audit.record_created(db, row)
    db.commit()
    return _read(row)


def update_connection(db: Session, connection_id: int, payload: ConnectionUpdate, employee: EmployeePrincipal) -> ConnectionRead:
    row = get_connection(db, connection_id, employee.organisation_id)
    before = audit.snapshot(row)
    sent = payload.model_dump(exclude_unset=True)
    if sent.get("name") is not None:
        row.name = sent["name"]
    if sent.get("url") is not None:
        url = _url(sent["url"])
        if _host(url) != _host(row.base_url) and not payload.secret:
            # the stored credential must not be sent to a host the caller picked
            raise AppError(422, "connectors.secret_required_for_new_address")
        row.base_url = url
    if sent.get("config") is not None:
        row.config = _config(_provider(row.provider), sent["config"])
    if payload.all_forms:
        row.form_ids = None
    elif payload.form_ids is not None:
        row.form_ids = _forms(db, employee.organisation_id, payload.form_ids)
    if payload.enabled is not None:
        row.enabled = payload.enabled
    if payload.secret:
        _seal(row, payload.secret)
        audit.record(db, "connector.secret_changed", entity=row, data={"title": row.name})
    if sent.get("url") is not None or payload.secret:
        row.last_check_at = row.last_check_ok = row.last_check_error = None
    audit.record_changes(db, row, before)
    db.commit()
    return _read(row)


def delete_connection(db: Session, connection_id: int, employee: EmployeePrincipal) -> None:
    """Its queue goes with it; what was already sent stays in the outside system."""
    row = get_connection(db, connection_id, employee.organisation_id)
    audit.record_deleted(db, row)
    repository.delete(db, row)
    db.commit()


# --- testing ------------------------------------------------------------------------------


def _info(row: Connection, provider: Provider) -> ConnectionInfo:
    try:
        secret = secrets.decrypt(row.secret_encrypted, context=_context(row))
    except secrets.SecretsUnavailable:
        raise AppError(503, "connectors.unavailable")
    except secrets.SecretsInvalid:
        raise AppError(409, "connectors.secret_unreadable")
    return ConnectionInfo(
        id=row.id, base_url=row.base_url, config=provider.config_model.model_validate(row.config or {}), secret=secret,
    )


def test_connection(db: Session, connection_id: int, employee: EmployeePrincipal) -> ConnectionCheck:
    """Signs in with the stored credential. A refusal is an answer (ok false
    and why), not an error of this call."""
    row = get_connection(db, connection_id, employee.organisation_id)
    provider = _provider(row.provider)
    info = _info(row, provider)
    result = ConnectionCheck(ok=False)
    try:
        checked = provider.test(info)
        result = ConnectionCheck(ok=checked.ok, info=checked.info)
    except ProviderError as exc:
        result = ConnectionCheck(ok=False, error=exc.code)
    row.last_check_at = _now()
    row.last_check_ok = result.ok
    row.last_check_error = result.error
    db.commit()
    return result


# --- the queue ----------------------------------------------------------------------------


def list_links(db: Session, connection_id: int, employee: EmployeePrincipal, *, status: Optional[str], limit: int) -> list[ConnectorLink]:
    row = get_connection(db, connection_id, employee.organisation_id)
    return repository.list_links(db, employee.organisation_id, row.id, status=status, limit=limit)


def retry_link(db: Session, connection_id: int, link_id: int, employee: EmployeePrincipal) -> LinkRead:
    row = get_connection(db, connection_id, employee.organisation_id)
    link = repository.get_link(db, link_id)
    if link is None or link.connection_id != row.id or link.organisation_id != employee.organisation_id:
        raise AppError(404, "connectors.link_not_found")
    if link.status != "failed":
        raise AppError(409, "connectors.link_not_failed")
    link.status, link.attempts, link.last_error, link.next_attempt_at = "pending", 0, None, _now()
    audit.record(db, "connector.link_retried", entity=row, data={"title": row.name, "submission_id": link.submission_id})
    db.commit()
    return LinkRead.model_validate(link)


def enqueue_response(db: Session, *, organisation_id: Optional[int], submission_id: int) -> int:
    """Queues a finished response for each connection of its own organisation
    that covers its form. Runs in the event relay's transaction (no commit)."""
    if organisation_id is None:
        return 0
    submission = submissions_repository.get_submission(db, submission_id)
    if submission is None or submission.form is None or submission.form.organisation_id != organisation_id:
        return 0
    # only customers' responses: not employees' and not anonymous ones
    if submission.customer_id is None and not submission.contact:
        return 0
    queued = 0
    for connection in repository.enabled_for_form(db, organisation_id, submission.form_id):
        queued += repository.add_link_once(
            db, organisation_id=organisation_id, connection_id=connection.id, submission_id=submission.id)
    return queued


def _summary(submission) -> ResponseSummary:
    contact = submission.contact or {}
    customer = submission.customer

    def pick(key: str) -> Optional[str]:
        value = contact.get(key) or (getattr(customer, key, None) if customer is not None else None)
        return str(value).strip() or None if value else None

    return ResponseSummary(
        submission_id=submission.id, form_name=submission.form.name,
        submitted_at=submission.submitted_at.isoformat() if submission.submitted_at else None,
        score=submission.score, first_name=pick("first_name"), last_name=pick("last_name"),
        email=pick("email"), phone=pick("phone"), link=f"{NotificationsEnv.APP_URL}/submissions/{submission.id}",
    )


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(60 * 2 ** max(attempts - 1, 0), Env.CONNECTORS_RETRY_BACKOFF_MAX_SECONDS))


def _fail(link: ConnectorLink, code: str, *, retryable: bool) -> None:
    link.last_error = code
    if retryable and link.attempts < Env.CONNECTORS_MAX_ATTEMPTS:
        link.status = "pending"
        link.next_attempt_at = _now() + _backoff(link.attempts)
    else:
        link.status = "failed"


def send_one(db: Session, link: ConnectorLink) -> None:
    """Sends one claimed link and records the outcome on it (no commit)."""
    connection = repository.get_connection(db, link.connection_id)
    submission = submissions_repository.get_submission(db, link.submission_id)
    # the link, the connection and the response must all be one organisation's
    if connection is None or submission is None or submission.form is None \
            or not (link.organisation_id == connection.organisation_id == submission.form.organisation_id):
        return _fail(link, "organisation_mismatch", retryable=False)
    provider = providers.get(connection.provider)
    if provider is None:
        return _fail(link, "provider_missing", retryable=False)
    try:
        info = _info(connection, provider)
    except AppError as exc:
        return _fail(link, exc.code.split(".")[-1], retryable=exc.status_code == 503)
    external = dict(link.external or {})
    try:
        provider.push_response(info, _summary(submission), external)
    except ProviderError as exc:
        link.external = external
        return _fail(link, exc.code, retryable=exc.retryable)
    except Exception as exc:  # a provider's bug must not stop the others
        logger.warning("connector {} link {}: {!r}", connection.provider, link.id, exc)
        link.external = external
        return _fail(link, "unexpected_error", retryable=True)
    link.external = external
    link.last_error = None
    if external.pop("nothing_to_send", False):
        link.external = external
        link.status, link.last_error = "skipped", "no_contact"
    else:
        link.status, link.sent_at = "sent", _now()


def deliver_due(db: Session, *, limit: Optional[int] = None, organisation_id: Optional[int] = None) -> dict[str, int]:
    """One worker run: claims due links (committed, so another worker skips
    them), sends each and commits each result. `organisation_id` limits it to
    one organisation (tests)."""
    counts = {"sent": 0, "skipped": 0, "failed": 0, "retrying": 0}
    rows = repository.claim_due(
        db, now=_now(), limit=limit or Env.CONNECTORS_DELIVER_BATCH_SIZE,
        hold=timedelta(seconds=Env.CONNECTORS_SENDING_TIMEOUT_SECONDS), organisation_id=organisation_id,
        today=subscription_policy.today(),
    )
    db.commit()
    for link in rows:
        with organisation_scope(db, link.organisation_id):
            send_one(db, link)
            counts["retrying" if link.status == "pending" else link.status] += 1
            db.commit()
    return counts
