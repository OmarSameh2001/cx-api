from datetime import date, datetime, timedelta
from typing import Optional, Sequence

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from modules.forms.model import Form
from modules.organisations.model import Organisation

from .model import Connection, ConnectorLink


def list_connections(db: Session, organisation_id: int) -> list[Connection]:
    return list(db.scalars(
        select(Connection).where(Connection.organisation_id == organisation_id).order_by(Connection.name, Connection.id)
    ))


def count_connections(db: Session, organisation_id: int) -> int:
    return db.scalar(select(func.count()).select_from(Connection).where(
        Connection.organisation_id == organisation_id)) or 0


def get_connection(db: Session, connection_id: int) -> Optional[Connection]:
    return db.get(Connection, connection_id)


def add(db: Session, row: object) -> object:
    db.add(row)
    db.flush()
    return row


def delete(db: Session, row: object) -> None:
    db.delete(row)


def forms_in_organisation(db: Session, organisation_id: int, form_ids: Sequence[int]) -> set[int]:
    """Which of `form_ids` are forms of the organisation."""
    if not form_ids:
        return set()
    return set(db.scalars(select(Form.id).where(Form.organisation_id == organisation_id, Form.id.in_(list(form_ids)))))


def counts_by_connection(db: Session, organisation_id: int) -> dict[int, dict[str, int]]:
    rows = db.execute(
        select(ConnectorLink.connection_id, ConnectorLink.status, func.count())
        .where(ConnectorLink.organisation_id == organisation_id)
        .group_by(ConnectorLink.connection_id, ConnectorLink.status)
    ).all()
    out: dict[int, dict[str, int]] = {}
    for connection_id, status, n in rows:
        key = "pending" if status == "sending" else status
        out.setdefault(connection_id, {})[key] = out.get(connection_id, {}).get(key, 0) + n
    return out


# --- links ------------------------------------------------------------------------------


def enabled_for_form(db: Session, organisation_id: int, form_id: int) -> list[Connection]:
    """The organisation's enabled connections that take this form's responses."""
    rows = db.scalars(select(Connection).where(Connection.organisation_id == organisation_id, Connection.enabled.is_(True)))
    return [c for c in rows if c.form_ids is None or form_id in c.form_ids]


def add_link_once(db: Session, *, organisation_id: int, connection_id: int, submission_id: int,
                  status: str = "pending", last_error: Optional[str] = None) -> bool:
    """False when this connection already has the response."""
    stmt = insert(ConnectorLink).values(
        organisation_id=organisation_id, connection_id=connection_id, submission_id=submission_id,
        status=status, last_error=last_error,
    ).on_conflict_do_nothing(constraint="uq_connector_links_connection_submission")
    return bool(db.execute(stmt).rowcount)


def list_links(db: Session, organisation_id: int, connection_id: int, *, status: Optional[str], limit: int) -> list[ConnectorLink]:
    stmt = select(ConnectorLink).where(
        ConnectorLink.organisation_id == organisation_id, ConnectorLink.connection_id == connection_id)
    if status:
        stmt = stmt.where(ConnectorLink.status == status)
    return list(db.scalars(stmt.order_by(ConnectorLink.id.desc()).limit(limit)))


def get_link(db: Session, link_id: int) -> Optional[ConnectorLink]:
    return db.get(ConnectorLink, link_id)


def claim_due(
    db: Session, *, now: datetime, limit: int, hold: timedelta, organisation_id: Optional[int] = None,
    today: Optional[date] = None,
) -> list[ConnectorLink]:
    """Takes up to `limit` links that are due, of enabled connections: pending
    ones, and ones left "sending" by a worker that died. They become
    "sending" until `now + hold`; SKIP LOCKED keeps two workers apart."""
    stmt = (
        select(ConnectorLink)
        .join(Connection, Connection.id == ConnectorLink.connection_id)
        .where(
            ConnectorLink.status.in_(("pending", "sending")),
            ConnectorLink.next_attempt_at <= now,
            Connection.enabled.is_(True),
        )
        .order_by(ConnectorLink.next_attempt_at)
        .limit(limit)
        .with_for_update(of=ConnectorLink, skip_locked=True)
    )
    if today is not None:
        # organisations whose subscription has ended aren't synced; their links
        # stay pending and go out if the subscription is renewed
        ended = select(Organisation.id).where(
            Organisation.subscription_end.is_not(None), Organisation.subscription_end < today,
        )
        stmt = stmt.where(ConnectorLink.organisation_id.not_in(ended))
    if organisation_id is not None:
        stmt = stmt.where(ConnectorLink.organisation_id == organisation_id)
    rows = list(db.scalars(stmt))
    for row in rows:
        row.status = "sending"
        row.attempts = (row.attempts or 0) + 1
        row.next_attempt_at = now + hold
    return rows
