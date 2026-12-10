from sqlalchemy.orm import Session

from modules.auth.dto import EmployeePrincipal
from modules.submissions.dto import EndingRead

from . import service
from .dto import (
    KioskCreate,
    KioskForm,
    KioskPaired,
    KioskPairingCode,
    KioskRead,
    KioskSubmitRequest,
    KioskSubmitResponse,
    KioskUpdate,
)
from .model import Kiosk


def _read(row: Kiosk) -> KioskRead:
    return KioskRead(
        id=row.id, name=row.name, form_id=row.form_id, unit_id=row.unit_id,
        form_name=row.form.name if row.form is not None else None,
        unit_name=row.unit.name if row.unit is not None else None,
        reset_seconds=row.reset_seconds, idle_seconds=row.idle_seconds, is_active=row.is_active,
        paired=row.token_hash is not None, pairing_expires_at=row.pairing_expires_at,
        paired_at=row.paired_at, last_seen_at=row.last_seen_at, created_at=row.created_at,
    )


def list_kiosks(db: Session, employee: EmployeePrincipal) -> list[KioskRead]:
    return [_read(r) for r in service.list_kiosks(db, employee.organisation_id)]


def get_kiosk(db: Session, kiosk_id: int, employee: EmployeePrincipal) -> KioskRead:
    return _read(service.get_kiosk(db, kiosk_id, employee.organisation_id))


def create_kiosk(db: Session, payload: KioskCreate, employee: EmployeePrincipal) -> KioskRead:
    return _read(service.create_kiosk(db, payload, employee))


def update_kiosk(db: Session, kiosk_id: int, payload: KioskUpdate, employee: EmployeePrincipal) -> KioskRead:
    return _read(service.update_kiosk(db, kiosk_id, payload, employee))


def delete_kiosk(db: Session, kiosk_id: int, employee: EmployeePrincipal) -> None:
    service.delete_kiosk(db, kiosk_id, employee)


def start_pairing(db: Session, kiosk_id: int, employee: EmployeePrincipal) -> KioskPairingCode:
    code, expires_at = service.start_pairing(db, kiosk_id, employee)
    return KioskPairingCode(code=code, expires_at=expires_at)


def pair(db: Session, code: str) -> KioskPaired:
    return KioskPaired(device_token=service.pair(db, code))


def kiosk_form(db: Session, kiosk: Kiosk) -> KioskForm:
    return service.kiosk_form(db, kiosk)


def submit(db: Session, kiosk: Kiosk, payload: KioskSubmitRequest) -> KioskSubmitResponse:
    submission, ending, duplicate = service.submit(db, kiosk, payload)
    return KioskSubmitResponse(
        submission_id=submission.id, duplicate=duplicate,
        ending=EndingRead.model_validate(ending) if ending else None,
    )
