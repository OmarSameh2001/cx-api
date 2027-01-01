from datetime import datetime
from typing import Annotated, Any, Literal, Optional

from pydantic import ConfigDict, Field, StringConstraints

from common.dto import CleanModel
from modules.schemas.fields import RowId

TaskKind = Literal["approval", "task", "revision", "form"]
TaskStatus = Literal["pending", "open", "done", "cancelled"]
Outcome = Literal["approved", "rejected", "done", "resubmitted"]

MAX_COMMENT = 2000
# made up by the caller for one decision, e.g. a UUID, and sent again when the
# request is repeated: then nothing happens twice
DecisionKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{8,64}$")]


class TaskDecision(CleanModel):
    model_config = ConfigDict(extra="forbid")
    outcome: Literal["approved", "rejected", "done"]
    comment: Optional[Annotated[str, StringConstraints(strip_whitespace=True, max_length=MAX_COMMENT)]] = None
    decision_key: DecisionKey


class TaskResubmit(CleanModel):
    """The returned response's new answers, all of them."""
    model_config = ConfigDict(extra="forbid")
    answers: dict[str, Any]
    decision_key: DecisionKey


class TaskReassign(CleanModel):
    model_config = ConfigDict(extra="forbid")
    employee_id: RowId


class Ref(CleanModel):
    """Someone or something by name; the name is null once it's deleted."""
    id: int
    name: Optional[str] = None


class TaskSummary(CleanModel):
    id: int
    kind: TaskKind
    status: TaskStatus
    # the workflow's name where the step's could say who sent the response
    title: str
    instance_id: int
    workflow_name: str
    form_name: Optional[str]
    submission_id: Optional[int]
    # who sent the response; null when it is anonymous or a customer's
    requester: Optional[Ref]
    # null: anyone with the role in the unit may take it, or it isn't told whose it is (assignee_hidden)
    assignee: Optional[Ref]
    assignee_hidden: bool
    # whose task it is, when the assignee has it by a delegation (E4.2). Null
    # too where that isn't told
    on_behalf_of: Optional[Ref]
    opened_at: Optional[datetime]
    # its deadline, null without one, and when that passed with it still open
    due_at: Optional[datetime]
    overdue_at: Optional[datetime]
    # its clock stands still: due_at moves on when it is resumed
    paused: bool
    outcome: Optional[Outcome]
    decided_at: Optional[datetime]


class PassedCondition(CleanModel):
    """A condition on the way here, and the branch that was taken."""
    node_id: str
    title: str
    # null: no branch's rule held, so it went by "default"
    branch: Optional[str]
    when: Optional[Any] = Field(description="the branch's rule")


class Reassignment(CleanModel):
    from_employee: Optional[Ref]
    to_employee: Ref
    # null: its deadline passed, and the workflow gave it to the head of the unit
    by: Optional[Ref]
    at: datetime


class TaskWhy(CleanModel):
    """Why it was routed here (T3.5.5)."""
    # which kind of rule named them: manager, unit_head, role, employee, or
    # requester (it was returned to them). Null once the response is anonymised
    rule: Optional[Literal["manager", "unit_head", "role", "employee", "requester"]]
    # whose manager or unit: the requester's, or that of who it is about
    of: Optional[Literal["requester", "subject"]] = None
    levels: Optional[int] = None
    # the managers passed on the way up, the one meant last
    path: list[Ref] = []
    role: Optional[Ref] = None
    unit: Optional[Ref] = None
    conditions: list[PassedCondition] = []
    reassigned: list[Reassignment] = []


class RequestAnswer(CleanModel):
    field_id: int
    key: Optional[str]
    question: str
    type: str
    options: Optional[list[str]]
    config: Optional[dict[str, Any]]
    answer: Optional[Any]
    # what a list or branch picker's answer, a code, stands for. Null for any
    # other question, and once the item or the branch is gone
    label: Optional[str]


class TaskRequest(CleanModel):
    """The response to decide on, as it is now."""
    submission_id: int
    submitted_at: Optional[datetime]
    edited_at: Optional[datetime]
    answers: list[RequestAnswer]


class FormStep(CleanModel):
    """The form a task asks to be filled in; the name is null once it's deleted."""
    form_id: int
    form_name: Optional[str]


class AnswerStarted(CleanModel):
    """The caller's attempt at it, to write and send like any response of theirs."""
    submission_id: int
    form_id: int


class TaskRead(TaskSummary):
    instructions: str
    mode: Optional[Literal["any", "all", "majority", "sequential"]]
    comment_required_on_reject: bool
    # an approval: a rejection goes back to who sent the response, to change it
    returns_on_reject: bool
    # what the caller may do with it now
    can_claim: bool
    can_decide: bool
    can_resubmit: bool
    # a form that isn't sent yet; if nobody has taken the task, to begin takes it
    can_answer: bool
    can_reassign: bool
    can_pause: bool
    can_resume: bool
    comment: Optional[str]
    # null unless the task is a form, and where its person isn't told
    form_step: Optional[FormStep]
    # the response its person is writing, or sent: told to them alone. Null once
    # its time ran out, and they begin again
    answer_submission_id: Optional[int]
    why: TaskWhy
    # null for someone who only looks after the workflows (workflows:read)
    request: Optional[TaskRequest]


class HistoryEntry(CleanModel):
    task_id: int
    kind: TaskKind
    status: TaskStatus
    title: str
    # counts up each time the workflow asks: those of one round were asked together
    round: int
    assignee: Optional[Ref]
    assignee_hidden: bool
    on_behalf_of: Optional[Ref]  # as in TaskSummary, like paused
    decided_by: Optional[Ref]
    outcome: Optional[Outcome]
    comment: Optional[str]
    opened_at: Optional[datetime]
    due_at: Optional[datetime]
    overdue_at: Optional[datetime]
    paused: bool
    decided_at: Optional[datetime]
