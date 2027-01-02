from datetime import datetime
from typing import Annotated, Any, Literal, Optional

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from common.dto import BAD_TEXT_MESSAGE, _walk, is_clean_text
from modules.schemas.fields import RowId

WorkflowStatus = Literal["draft", "live", "retired"]


def _clean(text: str) -> str:
    if not is_clean_text(text):
        raise ValueError(BAD_TEXT_MESSAGE)
    return text


# not CleanStr: pydantic doesn't check min_length on it once it's stripped
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120), AfterValidator(_clean)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000), AfterValidator(_clean)]


class WorkflowCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name
    description: Optional[Description] = None
    # a workflow document (document.py); the service checks it, so an error
    # can name the field. Without one it starts empty
    document: Optional[dict[str, Any]] = None


class WorkflowUpdate(BaseModel):
    """Only what is sent changes. The name and the document can't be null."""
    model_config = ConfigDict(extra="forbid")

    name: Name = ""
    description: Optional[Description] = None
    document: dict[str, Any] = {}


class WorkflowSummary(BaseModel):
    id: int
    name: str
    description: Optional[str]
    status: WorkflowStatus
    # the version that runs, or ran before it was retired
    version: Optional[int]
    created_by: Optional[int]
    created_at: datetime
    updated_at: datetime


class WorkflowRead(WorkflowSummary):
    document: dict[str, Any]
    # a fingerprint of the draft: send it back as If-Match to save or publish
    draft_etag: str
    has_unpublished_changes: bool


class VersionSummary(BaseModel):
    number: int
    published_at: datetime
    published_by: Optional[int]
    # null once they are deleted
    published_by_name: Optional[str]


class VersionRead(VersionSummary):
    document: dict[str, Any]


class ReferencesRead(BaseModel):
    """The names of what a document refers to by id, by id. One that was
    deleted, or isn't the organisation's, is missing."""
    forms: dict[int, str]
    roles: dict[int, str]
    units: dict[int, str]
    employees: dict[int, str]
    workflows: dict[int, str]
    tables: dict[int, str]  # only those the caller may read


class InputsRead(BaseModel):
    """What another workflow can give this one when it starts it."""
    workflow_id: int
    version: int
    # None: for the responses of any form
    form_id: Optional[int]
    # it has events of its own, so no other workflow can start it
    starts_by_itself: bool
    # the fields its rules read as fields.<name>, by name
    inputs: list[str]


class QuestionRead(BaseModel):
    """A question as the rule editor needs it, and no more: another key of
    the form's (an answer key, points, a rule of its own) is never added here
    without asking who reads it."""
    key: str
    question: str
    type: str
    options: Optional[list[str]]
    config: Optional[dict[str, Any]]


class HiddenFieldRead(BaseModel):
    key: str
    label: Optional[str]


class FormFieldsRead(BaseModel):
    form_id: int
    name: str
    questions: list[QuestionRead]  # in the order they are asked
    hidden_fields: list[HiddenFieldRead]


class IssueRead(BaseModel):
    """Something to fix before publishing, and where."""
    code: str
    node_id: Optional[str]
    edge_id: Optional[str]
    field: Optional[str] = Field(description="a dotted path inside the node, e.g. config.approvers.0.role_id")
    message: str


class CheckRead(BaseModel):
    issues: list[IssueRead]


class AffectedWorkflow(BaseModel):
    id: int
    name: str
    issues: list[IssueRead]


class AffectedDashboard(BaseModel):
    id: int
    name: str


class AffectedRead(BaseModel):
    """What doesn't fit a form as it is published now."""
    workflows: list[AffectedWorkflow]
    # empty without dashboards:read
    dashboards: list[AffectedDashboard]


# --- the simulator (E4.4) ---------------------------------------------------------


def _clean_answers(answers: dict[str, Any]) -> dict[str, Any]:
    _walk(answers)
    return answers


class SimulationRequest(BaseModel):
    """What a response would be, and what people would decide. Nothing is saved."""
    model_config = ConfigDict(extra="forbid")

    # the draft as it is in the editor; without it, as it was saved
    document: Optional[dict[str, Any]] = None
    # by question key or id
    answers: Annotated[dict[str, Any], Field(max_length=500), AfterValidator(_clean_answers)] = {}
    # who sends it. null: nobody the workflow knows, such as a customer
    requester_id: Optional[RowId] = None
    # the employee it is about, such as the one evaluated
    subject_id: Optional[RowId] = None
    # the unit it is about. null: the subject's, else it counts for the requester's
    unit_id: Optional[RowId] = None
    # instead of what the answers score
    score: Optional[float] = Field(default=None, ge=0, le=100)
    # by node id, one for each time the walk comes there; the last one repeats.
    # approval: approved, rejected, returned (on_reject "return"). wait: next,
    # timeout. sub_workflow: next, or how it ends (completed, approved, rejected)
    decisions: dict[str, Annotated[list[Annotated[str, Field(max_length=40)]], Field(max_length=50)]] = Field(
        default={}, max_length=200
    )


class SimulatedPerson(BaseModel):
    id: int
    name: str


class SimulatedStep(BaseModel):
    n: int
    node_id: str
    type: str
    title: str
    # null at an end, and where it stopped. "returned": back to the requester, and from the start again
    port: Optional[str] = None
    # assumed: people, time or another workflow decide it
    status: Literal["done", "assumed", "stopped"] = "done"
    # whom it asks or tells, those the caller may look up; the others are only counted
    people: list[SimulatedPerson] = []
    hidden_people: int = 0
    flags: list[Literal["no_approver", "requester_excluded", "not_written", "not_sent", "lookup_hidden", "response_assumed"]] = []
    # the branch's label, the other workflow's name, or what happens to a row
    detail: Optional[str] = None


class StoppedRead(BaseModel):
    code: str
    message: str


class FormProblem(BaseModel):
    """What a submit would refuse."""
    field: str  # the question's key
    message: str


class SimulatedForm(BaseModel):
    problems: list[FormProblem]


class SimulationRead(BaseModel):
    steps: list[SimulatedStep]
    outcome: Optional[Literal["completed", "approved", "rejected"]]
    stopped: Optional[StoppedRead]
    score: Optional[float]
    form: SimulatedForm
