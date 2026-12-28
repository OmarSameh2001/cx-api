from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel


class JobRunRead(BaseModel):
    name: str
    ok: bool
    attempts: int
    result: Any = None
    error: Optional[str] = None


class TickResponse(BaseModel):
    runner: Literal["inline", "celery"]
    ran: list[JobRunRead] = []
    not_due: list[str] = []


# --- health (T3.7.6): counts and times only, never what is in the queues, whose
# it is, or why a job failed


class QueueHealthRead(BaseModel):
    name: Literal["events", "workflow_steps", "deadlines", "deliveries"]
    depth: int  # due now and not taken yet
    lag_seconds: Optional[int]  # how long the oldest has been due; null when the queue is empty


class PulseRead(BaseModel):
    ok: bool  # for /internal/jobs/health the other jobs people wait for count too
    # when the deadline job last finished without an error; null: not known to have run
    deadlines_last_run_at: Optional[datetime]


class WorkerHealthRead(PulseRead):
    runner: Literal["inline", "celery"]
    checked_at: datetime
    deadlines_alert_after_seconds: int
    queues: list[QueueHealthRead]
    failed_jobs_24h: int
