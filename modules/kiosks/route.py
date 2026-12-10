from typing import Optional

from fastapi import APIRouter, Depends, Header, Request, Response, status
from sqlalchemy.orm import Session

from common.decorator.permission import require_permission
from common.rate_limit import client_ip, enforce
from config import KioskEnv
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller, service
from .dto import (
    KioskCreate,
    KioskForm,
    KioskPaired,
    KioskPairingCode,
    KioskPairRequest,
    KioskRead,
    KioskSubmitRequest,
    KioskSubmitResponse,
    KioskUpdate,
)
from .model import Kiosk

router = APIRouter(prefix="/kiosks", tags=["kiosks"])


@router.get("", response_model=list[KioskRead])
@require_permission("kiosks:read")
def list_kiosks(db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    """The organisation's kiosk tablets (T2.10.18)."""
    return controller.list_kiosks(db, employee)


@router.post("", response_model=KioskRead, status_code=status.HTTP_201_CREATED)
@require_permission("kiosks:create")
def create_kiosk(
    payload: KioskCreate, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """For one of the caller's forms with a public link and one active branch."""
    return controller.create_kiosk(db, payload, employee)


@router.get("/{kiosk_id}", response_model=KioskRead)
@require_permission("kiosks:read")
def get_kiosk(kiosk_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    return controller.get_kiosk(db, kiosk_id, employee)


@router.patch("/{kiosk_id}", response_model=KioskRead)
@require_permission("kiosks:update")
def update_kiosk(
    kiosk_id: int, payload: KioskUpdate,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.update_kiosk(db, kiosk_id, payload, employee)


@router.post("/{kiosk_id}/pairing", response_model=KioskPairingCode)
@require_permission("kiosks:update")
def start_pairing(kiosk_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    """A code to type on the tablet. A tablet paired before stops working."""
    return controller.start_pairing(db, kiosk_id, employee)


@router.delete("/{kiosk_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_permission("kiosks:delete")
def delete_kiosk(kiosk_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    controller.delete_kiosk(db, kiosk_id, employee)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- the tablet: no login, its own token ---------------------------------------------

public_router = APIRouter(prefix="/public/kiosk", tags=["public"])


def current_kiosk(
    db: Session = Depends(get_db),
    x_kiosk_token: Optional[str] = Header(default=None, max_length=128),
) -> Kiosk:
    return service.device(db, x_kiosk_token)


@public_router.post("/pair", response_model=KioskPaired)
def pair_kiosk(payload: KioskPairRequest, request: Request, db: Session = Depends(get_db)):
    """Trades a pairing code for the tablet's token. Few tries per address:
    the code is short."""
    enforce(f"kiosk-pair:{client_ip(request)}", KioskEnv.KIOSK_PAIRS_PER_MINUTE_PER_IP, 60)
    return controller.pair(db, payload.code)


@public_router.get("", response_model=KioskForm)
def get_kiosk_form(db: Session = Depends(get_db), kiosk: Kiosk = Depends(current_kiosk)):
    enforce(f"kiosk-load:{kiosk.id}", KioskEnv.KIOSK_LOADS_PER_MINUTE, 60)
    return controller.kiosk_form(db, kiosk)


@public_router.post(
    "/submit", response_model=KioskSubmitResponse, response_model_exclude_none=True,
    status_code=status.HTTP_201_CREATED,
)
def submit_from_kiosk(
    payload: KioskSubmitRequest, db: Session = Depends(get_db), kiosk: Kiosk = Depends(current_kiosk),
):
    """A response, kept once per client_id: sent again, it answers with the
    first one's id and `duplicate`."""
    enforce(f"kiosk-submit:{kiosk.id}", KioskEnv.KIOSK_SUBMITS_PER_MINUTE, 60)
    return controller.submit(db, kiosk, payload)
