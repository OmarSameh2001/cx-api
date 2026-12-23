"""Kiosk tablets (E2.10, T2.10.18 and T2.10.19).

A kiosk belongs to one organisation and takes responses to one of its forms
for one of its branches. An employee with kiosks:create makes it and a
pairing code; the tablet trades the code, once, for a secret token it sends
with every call. Pairing again unpairs the old tablet. Only hashes of the
code and the token are stored.

The tablet answers through the form's public link rules (modules.public_api),
except that its token stands in for the CAPTCHA and every response is about
its branch. Each response carries an id the tablet made, so one sent twice
(a lost reply, the offline queue) is kept once.

Another organisation's kiosk is a 404. Changes go to the audit log.
"""

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.db_scope import enter_organisation
from common.errors import AppError
from config import KioskEnv as Env
from db import system_session
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.forms import access as form_access
from modules.forms import repository as forms_repository
from modules.forms.service import published
from modules.units import repository as units_repository

from . import repository
from .dto import KioskCreate, KioskUpdate
from .model import Kiosk

# no 0/O or 1/I, easy to read off a screen and type on a tablet
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 8
# how far ahead of the server a tablet's clock may be
CLOCK_SKEW = timedelta(minutes=5)
# last_seen_at is written at most this often
SEEN_EVERY = timedelta(minutes=1)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _normal_code(code: str) -> str:
    return "".join(ch for ch in code.upper() if ch.isalnum())


# --- managing kiosks (signed-in staff) ------------------------------------------------


def list_kiosks(db: Session, organisation_id: int) -> list[Kiosk]:
    return repository.list_kiosks(db, organisation_id)


def get_kiosk(db: Session, kiosk_id: int, organisation_id: int) -> Kiosk:
    row = repository.get_kiosk(db, kiosk_id)
    if row is None or row.organisation_id != organisation_id:
        raise AppError(404, "kiosks.not_found")
    return row


def _check_form(db: Session, form_id: int, employee: EmployeePrincipal):
    """One of the caller's organisation's forms they manage, with a public
    link and no file questions (a tablet keeps answers, not files, offline)."""
    form = forms_repository.get_form(db, form_id)
    if form is None or form.organisation_id != employee.organisation_id \
            or not form_access.can_manage_form(employee, form):
        raise AppError(404, "kiosks.form_not_found")
    if form.type != "questionnaire" or "customer" not in (form.submitter_type or []) or not form.public_token:
        raise AppError(422, "kiosks.form_not_public")
    view = published(form)
    if view is None:
        raise AppError(422, "kiosks.form_not_published")
    if any(f.type == "file" for f in view.fields):
        raise AppError(422, "kiosks.file_questions")
    return form


def _check_branch(db: Session, unit_id: int, organisation_id: int):
    unit = units_repository.get_unit(db, unit_id)
    if unit is None or unit.organisation_id != organisation_id:
        raise AppError(404, "kiosks.branch_not_found")
    if unit.type != "branch" or not unit.is_active:
        raise AppError(422, "kiosks.not_a_branch")
    return unit


def create_kiosk(db: Session, payload: KioskCreate, employee: EmployeePrincipal) -> Kiosk:
    _check_form(db, payload.form_id, employee)
    _check_branch(db, payload.unit_id, employee.organisation_id)
    row = repository.add(db, Kiosk(
        organisation_id=employee.organisation_id, name=payload.name, form_id=payload.form_id,
        unit_id=payload.unit_id, reset_seconds=payload.reset_seconds, idle_seconds=payload.idle_seconds,
        is_active=True,
        created_by=employee.id,
    ))
    audit.record_created(db, row)
    db.commit()
    return row


def update_kiosk(db: Session, kiosk_id: int, payload: KioskUpdate, employee: EmployeePrincipal) -> Kiosk:
    row = get_kiosk(db, kiosk_id, employee.organisation_id)
    before = audit.snapshot(row)
    changes = payload.model_dump(exclude_unset=True, exclude_none=True)
    if "form_id" in changes and changes["form_id"] != row.form_id:
        _check_form(db, changes["form_id"], employee)
    if "unit_id" in changes and changes["unit_id"] != row.unit_id:
        _check_branch(db, changes["unit_id"], employee.organisation_id)
    for key, value in changes.items():
        setattr(row, key, value)
    audit.record_changes(db, row, before)
    db.commit()
    return row


def delete_kiosk(db: Session, kiosk_id: int, employee: EmployeePrincipal) -> None:
    """The tablet stops working; its responses stay."""
    row = get_kiosk(db, kiosk_id, employee.organisation_id)
    audit.record_deleted(db, row)
    repository.delete(db, row)
    db.commit()


def start_pairing(db: Session, kiosk_id: int, employee: EmployeePrincipal) -> tuple[str, datetime]:
    """A new code for the tablet to type. The tablet paired before, if any,
    stops working now."""
    row = get_kiosk(db, kiosk_id, employee.organisation_id)
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
    row.pairing_code_hash = _hash(code)
    row.pairing_expires_at = _now() + timedelta(minutes=Env.KIOSK_PAIRING_MINUTES)
    row.token_hash = None
    row.paired_at = None
    audit.record(db, "kiosk.pairing_started", entity=row, data={"name": row.name})
    db.commit()
    return code, row.pairing_expires_at


# --- the tablet (no login: its token) ---------------------------------------------------


def _enter_its_organisation(db: Session, lookup: Callable[[Session, str], Optional[int]], hashed: str) -> bool:
    """A tablet isn't signed in: its code or token says whose kiosk it is. Only
    that is asked across organisations; then the request works for that one
    organisation. False when nobody's."""
    with system_session() as system_db:
        organisation_id = lookup(system_db, hashed)
    if organisation_id is None:
        return False
    enter_organisation(db, organisation_id)
    return True


def pair(db: Session, code: str) -> str:
    """The device token for a valid code, which then stops working. A wrong,
    used or expired code all read the same."""
    hashed = _hash(_normal_code(code))
    if not _enter_its_organisation(db, repository.organisation_of_code_hash, hashed):
        raise AppError(404, "kiosks.code_invalid")
    row = repository.get_by_code_hash(db, hashed, lock=True)
    if row is None or row.pairing_expires_at is None or row.pairing_expires_at < _now() or not row.is_active:
        raise AppError(404, "kiosks.code_invalid")
    token = secrets.token_urlsafe(32)
    row.token_hash = _hash(token)
    row.pairing_code_hash = None
    row.pairing_expires_at = None
    row.paired_at = row.last_seen_at = _now()
    audit.record(db, "kiosk.paired", entity=row, actor_id=None, data={"name": row.name})
    db.commit()
    return token


def device(db: Session, token: Optional[str]) -> Kiosk:
    """The kiosk this token belongs to. Unpaired (no token, a wrong one, one
    replaced by a new pairing, a deleted kiosk) is a 401; paused, a 409."""
    if not token or len(token) > 128:
        raise AppError(401, "kiosks.unpaired")
    hashed = _hash(token)
    if not _enter_its_organisation(db, repository.organisation_of_token_hash, hashed):
        raise AppError(401, "kiosks.unpaired")
    row = repository.get_by_token_hash(db, hashed)
    if row is None:
        raise AppError(401, "kiosks.unpaired")
    if not row.is_active:
        raise AppError(409, "kiosks.paused")
    now = _now()
    if row.last_seen_at is None or now - row.last_seen_at > SEEN_EVERY:
        row.last_seen_at = now
        db.commit()
    return row


def _ready(db: Session, row: Kiosk):
    """Its form and branch, still fit for a kiosk: either may have changed
    since it was set up."""
    form, unit = row.form, row.unit
    if form is None or form.organisation_id != row.organisation_id or not form.public_token:
        raise AppError(409, "kiosks.form_not_public")
    if unit is None or unit.organisation_id != row.organisation_id or not unit.is_active:
        raise AppError(409, "kiosks.branch_closed")
    return form, unit


def kiosk_form(db: Session, row: Kiosk):
    """What the tablet shows: its settings and the form as a public link
    serves it, about its branch, with no CAPTCHA."""
    from modules.public_api import service as public_service
    from modules.public_api.dto import PublicSubject
    from modules.submissions import subject as subjects

    from .dto import KioskForm, KioskInfo

    form, unit = _ready(db, row)
    read = public_service.public_form_read(db, form.public_token)
    employee_mode, _ = subjects.modes(form)
    read = read.model_copy(update={
        "captcha": None,
        "invite": None,
        "subject": PublicSubject(employee_name=None, unit_name=unit.name),
        # a kiosk gives the branch, never an employee
        "subject_missing": employee_mode == "required",
    })
    return KioskForm(
        kiosk=KioskInfo(
            name=row.name, branch_name=unit.name, reset_seconds=row.reset_seconds,
            idle_seconds=row.idle_seconds, form_token=form.public_token,
        ),
        form=read,
    )


def _answered_at(value: Optional[datetime]) -> Optional[datetime]:
    """When the answers were given, if the tablet's clock is believable."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    now = _now()
    if value > now + CLOCK_SKEW:
        raise AppError(422, "kiosks.answered_in_future")
    if value < now - timedelta(days=Env.KIOSK_OFFLINE_MAX_DAYS):
        raise AppError(422, "kiosks.answered_too_long_ago", days=Env.KIOSK_OFFLINE_MAX_DAYS)
    return min(value, now)


def submit(db: Session, row: Kiosk, payload):
    """A response from the tablet, kept once per client_id. Returns the
    submission, the ending it earned (None when already received) and
    whether it had been received before."""
    from modules.public_api import service as public_service

    earlier = repository.received(db, row.id, payload.client_id)
    if earlier is not None:
        return earlier, None, True
    form, _ = _ready(db, row)
    answered_at = _answered_at(payload.answered_at)
    # what only a link carries never comes from a kiosk
    clean = payload.model_copy(update={
        "resume_token": None, "invite": None, "prefill": None, "captcha_token": None, "device_id": None,
    })
    try:
        submission, ending, _live = public_service.submit_public(
            db, token=form.public_token, payload=clean, kiosk=row, client_id=payload.client_id,
            answered_at=answered_at,
        )
    except IntegrityError:
        # the same response sent twice at once: the other request kept it
        db.rollback()
        earlier = repository.received(db, row.id, payload.client_id)
        if earlier is None:
            raise
        return earlier, None, True
    return submission, ending, False
