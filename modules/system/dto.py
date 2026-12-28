from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel

# Codes, times and counts only: never an organisation, a person, an error's
# text, an address or a setting's value.

CheckStatus = Literal["ok", "warning", "down", "off"]


class CheckRead(BaseModel):
    key: str
    group: Literal["jobs", "services", "channels", "deployment"]
    status: CheckStatus
    code: Optional[str] = None  # what is wrong; null when there is nothing to say
    data: dict[str, Any] = {}


class JobHealthRead(BaseModel):
    name: str
    every_seconds: int
    last_run_at: Optional[datetime]  # when it last finished without an error
    # late also when its last run failed and the next is far off; unknown without Redis
    status: Literal["ok", "late", "never", "off", "unknown"]


class QueueRead(BaseModel):
    name: Literal["events", "workflow_steps", "deadlines", "deliveries"]
    depth: int  # due now and not taken yet
    lag_seconds: Optional[int]  # how long the oldest has been due; null when the queue is empty
    status: Literal["ok", "warning"]


class FailedJobRead(BaseModel):
    name: str
    count: int
    last_at: datetime


class SystemHealthRead(BaseModel):
    checked_at: datetime
    status: Literal["ok", "warning", "down"]
    runner: Literal["inline", "celery"]
    checks: list[CheckRead]
    jobs: list[JobHealthRead]
    queues: list[QueueRead]  # empty when they couldn't be counted: see the system_database check
    failed_jobs: list[FailedJobRead]  # in the last 24 hours, the most frequent first
    # null when they couldn't be counted
    stopped_workflows_24h: Optional[int]
    waiting_workflows: Optional[int]
