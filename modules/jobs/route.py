from typing import Optional

from fastapi import APIRouter, Depends, Header, Response, status
from sqlalchemy.orm import Session

from common.decorator.platform_admin import platform_admin_db

from . import controller
from .dto import PulseRead, TickResponse, WorkerHealthRead

# Called by a scheduler, not a user: no login, a shared secret instead.
router = APIRouter(prefix="/internal/jobs", tags=["internal"])
platform_router = APIRouter(prefix="/jobs", tags=["jobs"])


# GET too, because Vercel Cron only sends GET
@router.api_route("/tick", methods=["GET", "POST"], response_model=TickResponse)
def tick(authorization: Optional[str] = Header(default=None)):
    return controller.tick(authorization=authorization)


@router.get("/health", response_model=PulseRead)
def pulse(response: Response, authorization: Optional[str] = Header(default=None)):
    """For an uptime monitor: 503 when the scheduler, the event relay, the
    messages or the deadline job is late, or when that can't be known."""
    found = controller.pulse(authorization=authorization)
    if not found.ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return found


@platform_router.get("/health", response_model=WorkerHealthRead)
def worker_health(db: Session = Depends(platform_admin_db)):
    """The background worker over every organisation, for platform admins."""
    return controller.worker_health(db)
