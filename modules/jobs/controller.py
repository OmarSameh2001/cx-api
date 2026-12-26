import hmac
from typing import Optional

from sqlalchemy.orm import Session

from common.errors import AppError
from config import RedisEnv

from . import health, service
from .dto import PulseRead, TickResponse, WorkerHealthRead


def _check_cron_secret(authorization: Optional[str]) -> None:
    if not RedisEnv.JOBS_CRON_SECRET:
        # disabled: look like any unknown path
        raise AppError(404, "common.not_found")
    expected = f"Bearer {RedisEnv.JOBS_CRON_SECRET}"
    if not authorization or not hmac.compare_digest(authorization.encode(), expected.encode()):
        raise AppError(401, "jobs.invalid_cron_secret")


def tick(*, authorization: Optional[str]) -> TickResponse:
    _check_cron_secret(authorization)
    return TickResponse.model_validate(service.run_scheduled_jobs())


def pulse(*, authorization: Optional[str]) -> PulseRead:
    _check_cron_secret(authorization)
    return health.pulse()


def worker_health(db: Session) -> WorkerHealthRead:
    return health.read(db)
