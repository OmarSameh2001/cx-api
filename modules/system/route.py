from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from common.decorator.platform_admin import platform_admin_db

from . import controller
from .dto import SystemHealthRead

# Over every organisation, so for platform admins only
router = APIRouter(prefix="/system", tags=["system"])


@router.get("/health", response_model=SystemHealthRead)
def health(_: Session = Depends(platform_admin_db)):
    """What works and what doesn't: background jobs, services, channels and
    the deployment's settings. Only states, times and counts."""
    return controller.health()
