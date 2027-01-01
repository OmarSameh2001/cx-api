from datetime import datetime
from typing import Literal, Optional

from common.dto import CleanModel

InstanceStatus = Literal["running", "waiting", "completed", "failed", "cancelled"]


class InstanceStep(CleanModel):
    """The node it stands at, or ended at. Blank where that could say who sent
    the response: it was sent before its form was made anonymous."""
    node_id: str
    # "" for one without a name
    title: str
    # null when the version doesn't have the node
    type: Optional[str]


class InstanceSummary(CleanModel):
    """One run. It names no person and shows nothing of the answers: those are
    on its tasks, for who may see them."""
    id: int
    workflow_id: int
    workflow_name: str
    version: int
    status: InstanceStatus
    outcome: Optional[str]
    form_name: Optional[str]
    submission_id: Optional[int]
    step: InstanceStep
    # why it stopped, as a code and in words
    error: Optional[str]
    error_message: Optional[str]
    # the run that started this one
    parent_id: Optional[int]
    # where the step is blank, only the day of what happened since it began
    started_at: datetime
    updated_at: datetime
    finished_at: Optional[datetime]
    # when it goes on by itself; null too when an answer said the date
    wake_at: Optional[datetime]


class StuckInstance(InstanceSummary):
    # failed: it stopped on an error. late: its next step should have been
    # taken. nobody: none of those it waits for is there to act
    reason: Literal["failed", "late", "nobody"]


class ChildInstance(CleanModel):
    id: int
    workflow_name: str
    status: InstanceStatus
    outcome: Optional[str]


class InstanceRead(InstanceSummary):
    # 0 where the step is blank
    steps_done: int
    # how often the next step was tried
    attempts: int
    open_tasks: int
    # the runs it started, oldest first
    children: list[ChildInstance]
    # what the caller may do with it now
    can_cancel: bool
    can_retry: bool
