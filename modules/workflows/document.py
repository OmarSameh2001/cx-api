"""The workflow document, `workflow/1.x`: what the canvas draws, a draft
stores and a published version keeps (E3.3).

A document is a list of nodes and the edges between them. Each edge leaves a
node by one of its ports (`output_ports`): an approval has "approved" and
"rejected", a condition one per branch and "default", most others "next".

Two levels of strictness:
- Here, on every save: what is written must be well formed. Wrong types,
  unknown fields, a malformed rule or an edge to a node that isn't there are
  refused, with the path of the bad field.
- In checks.py, before publishing: what is still missing. The canvas saves as
  it is drawn, so a node just dropped on it is empty and must still save.
  A field is Optional here for that reason only, and checks.py requires it.
"""

from typing import Annotated, Any, Literal, Optional, Union

from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError

from modules.schemas.fields import Document, Label, Name, Part, PartId, Rule, RowId

SCHEMA = "workflow/1.0"
MAX_NODES = 200
MAX_EDGES = 500
MAX_PEOPLE = 10
MAX_PASSES = 20
# how many workflows may start each other in a row, below the first one
MAX_DEPTH = 5
# how many runs of other workflows one response may come to, below the first
# one: each level multiplies the last. Refused before publishing, counting a
# step once (checks.py)
MAX_STARTED = 200
# the same while it runs, where loops, and a response that is sent back, take
# a step again (sub_workflows.py)
MAX_FAMILY = 1000

TriggerEvent = Literal["submission.submitted", "submission.late", "submission.graded"]
Channel = Literal["in_app", "email", "sms", "whatsapp", "slack", "teams"]
Fields = Annotated[dict[Name, Rule], Field(max_length=50)]


# --- people ---------------------------------------------------------------------

# whose manager or unit: who sent the submission, or who it is about (a rated
# employee and their branch)
About = Literal["requester", "subject"]


class ManagerRule(Part):
    """The line manager, `levels` up."""
    kind: Literal["manager"]
    of: About = "requester"
    levels: int = Field(default=1, ge=1, le=10)


class UnitHeadRule(Part):
    """The head of a unit: of `unit_id`, or without one of the person's."""
    kind: Literal["unit_head"]
    of: About = "requester"
    unit_id: Optional[RowId] = None


class RoleRule(Part):
    """Who holds a role in a unit: `unit_id` (HR has its own unit), or
    without one the person's."""
    kind: Literal["role"]
    of: About = "requester"
    role_id: Optional[RowId] = None
    unit_id: Optional[RowId] = None


class EmployeeRule(Part):
    kind: Literal["employee"]
    employee_id: Optional[RowId] = None


class RequesterRule(Part):
    """Who sent the submission. Never an approver: nobody approves their own."""
    kind: Literal["requester"]


ApproverRule = Annotated[
    Union[ManagerRule, UnitHeadRule, RoleRule, EmployeeRule], Field(discriminator="kind")
]
PersonRule = Annotated[
    Union[ManagerRule, UnitHeadRule, RoleRule, EmployeeRule, RequesterRule], Field(discriminator="kind")
]


# --- what each node type is set to --------------------------------------------------


class TriggerConfig(Part):
    """Starts an instance when one of `events` happens to a response of the
    form and `filter` holds (none: always). `fields` are worked out then and
    kept with the instance; later rules read them as fields.<name>.

    No events: only another workflow starts it (a sub_workflow node), whose
    `inputs` become its fields. It then needs no form."""
    events: list[TriggerEvent] = Field(default=["submission.submitted"], max_length=3)
    form_id: Optional[RowId] = None
    filter: Optional[Rule] = None
    fields: Fields = {}


class Branch(Part):
    id: PartId  # the port its edge leaves by
    label: Label = ""
    when: Optional[Rule] = None


class ConditionConfig(Part):
    """The first branch whose rule holds is taken; none does: "default"."""
    branches: list[Branch] = Field(default=[], max_length=20)

    @model_validator(mode="after")
    def _distinct(self):
        ids = [b.id for b in self.branches]
        if "default" in ids or len(ids) != len(set(ids)):
            raise PydanticCustomError("branch_ids", "Each branch needs its own id, other than \"default\"")
        return self


# How the people of a step are told about it: that it is theirs, reminders and
# escalations. Slack and Teams go to the organisation's channel. [] is nobody
Channels = Annotated[list[Channel], Field(max_length=6)]


class EscalateNotify(Part):
    """Tell these people. The task stays where it is."""
    kind: Literal["notify"]
    recipients: list[PersonRule] = Field(default=[], max_length=MAX_PEOPLE)


class EscalateReassign(Part):
    """Give the task to the head of a unit."""
    kind: Literal["reassign"]
    to: UnitHeadRule = Field(default_factory=lambda: UnitHeadRule(kind="unit_head"))


class Deadline(Part):
    """How long people have, from when they are asked. On the business clock
    only the organisation's working hours count, and a day is one working day;
    on the calendar clock every hour does (T3.6.3)."""
    amount: int = Field(ge=1, le=10_000)
    unit: Literal["minutes", "hours", "days"] = "hours"
    clock: Literal["business", "calendar"] = "business"
    # one reminder once this much of the time is gone; None: no reminder
    remind_at_percent: Optional[int] = Field(default=75, ge=1, le=99)
    # what happens when it passes. None: those asked are told it is overdue
    escalation: Optional[Annotated[Union[EscalateNotify, EscalateReassign], Field(discriminator="kind")]] = None


class ApprovalConfig(Part):
    approvers: list[ApproverRule] = Field(default=[], max_length=MAX_PEOPLE)
    # sequential: one after the other, in the order listed
    mode: Literal["any", "all", "majority", "sequential"] = "any"
    # route: leave by "rejected". return: back to the requester, who edits
    # and sends it again into the same instance
    on_reject: Literal["route", "return"] = "route"
    comment_required_on_reject: bool = False
    deadline: Optional[Deadline] = None
    channels: Channels = ["in_app", "email"]


class TaskConfig(Part):
    """Something a person does and marks as done."""
    assignees: list[PersonRule] = Field(default=[], max_length=MAX_PEOPLE)
    instructions: str = Field(default="", max_length=2000)
    deadline: Optional[Deadline] = None
    channels: Channels = ["in_app", "email"]


class FormConfig(Part):
    """A form a person answers before the workflow goes on. Later rules read
    the answers as forms.<node id>.<key>."""
    form_id: Optional[RowId] = None
    assignee: Optional[PersonRule] = None
    instructions: str = Field(default="", max_length=2000)
    deadline: Optional[Deadline] = None
    channels: Channels = ["in_app", "email"]


class SetReviewStatus(Part):
    """The review status of the submission that started the workflow."""
    action: Literal["submission.set_review_status"]
    status: Optional[Literal["in_review", "approved", "rejected"]] = None


class RowMatch(Part):
    """Which row of a table: the one whose `column` holds the value. "id" is
    the row's own id, which rows.<node id>.id and a link hold."""
    column: Optional[Name] = None
    value: Optional[Rule] = None


class _TableAction(Part):
    table_id: Optional[RowId] = None


# what goes into each column, by its key. "" empties one; null isn't chosen yet
Values = Annotated[dict[Name, Rule], Field(max_length=100)]


class InsertRow(_TableAction):
    """Adds a row to a data table (E4.3). One for each run: coming here again
    changes the row it made."""
    action: Literal["table.insert_row"]
    values: Values = {}


class UpdateRow(_TableAction):
    """Changes the row that matches. None does: nothing happens."""
    action: Literal["table.update_row"]
    match: RowMatch = Field(default_factory=RowMatch)
    values: Values = {}


class UpsertRow(_TableAction):
    """Changes the row that matches, or adds one that will."""
    action: Literal["table.upsert_row"]
    match: RowMatch = Field(default_factory=RowMatch)
    values: Values = {}


class FindRow(_TableAction):
    """Looks a row up and changes nothing. Later rules read it, like the row of
    the other three, as rows.<node id>.<column>."""
    action: Literal["table.find_row"]
    match: RowMatch = Field(default_factory=RowMatch)


TABLE_ACTIONS = (InsertRow, UpdateRow, UpsertRow, FindRow)


class ActionConfig(Part):
    """A change the app makes by itself. A new one joins the union."""
    run: Optional[Annotated[
        Union[SetReviewStatus, InsertRow, UpdateRow, UpsertRow, FindRow], Field(discriminator="action")
    ]] = None


class NotifyConfig(Part):
    """`template` is a key of notifications/templates.py, and `params` fill
    its placeholders. "system.message" is free text: {title} and {body}."""
    recipients: list[PersonRule] = Field(default=[], max_length=MAX_PEOPLE)
    template: Optional[Annotated[str, Field(max_length=100)]] = None
    params: Fields = {}
    channels: Channels = ["in_app"]


class Duration(Part):
    amount: int = Field(ge=1, le=10_000)
    unit: Literal["minutes", "hours", "days"]


# what becomes of the response that a wait can be for: its score is final, or
# its review ended
WaitEvent = Literal["submission.graded", "submission.reviewed"]


class WaitConfig(Part):
    """Waits for a time after the step starts, until the date a rule gives, or
    for an event. With an event and a time, whichever comes first: it leaves
    by "timeout" when that is the time."""
    duration: Optional[Duration] = None
    until: Optional[Rule] = None
    event: Optional[WaitEvent] = None

    @model_validator(mode="after")
    def _one(self):
        if self.duration is not None and self.until is not None:
            raise PydanticCustomError("wait_one", "Wait for a duration or until a date, not both")
        return self


class SubWorkflowConfig(Part):
    """Runs another workflow and waits for it; `inputs` become its fields. How
    it ended is this node's decision, for later rules."""
    workflow_id: Optional[RowId] = None
    inputs: Fields = {}


class EndConfig(Part):
    outcome: Literal["completed", "approved", "rejected"] = "completed"
    # how the requester is told it was approved or rejected. "completed" tells
    # nobody: a notify node says what there is to say
    channels: Channels = ["in_app", "email"]


# --- nodes and edges --------------------------------------------------------------


class Position(Part):
    x: float = Field(default=0, ge=-1_000_000, le=1_000_000)
    y: float = Field(default=0, ge=-1_000_000, le=1_000_000)


class NodeBase(Part):
    id: PartId
    name: Label = ""
    position: Position = Field(default_factory=Position)


class TriggerNode(NodeBase):
    type: Literal["trigger"]
    config: TriggerConfig = Field(default_factory=TriggerConfig)


class ConditionNode(NodeBase):
    type: Literal["condition"]
    config: ConditionConfig = Field(default_factory=ConditionConfig)


class ApprovalNode(NodeBase):
    type: Literal["approval"]
    config: ApprovalConfig = Field(default_factory=ApprovalConfig)


class TaskNode(NodeBase):
    type: Literal["task"]
    config: TaskConfig = Field(default_factory=TaskConfig)


class FormNode(NodeBase):
    type: Literal["form"]
    config: FormConfig = Field(default_factory=FormConfig)


class ActionNode(NodeBase):
    type: Literal["action"]
    config: ActionConfig = Field(default_factory=ActionConfig)


class NotifyNode(NodeBase):
    type: Literal["notify"]
    config: NotifyConfig = Field(default_factory=NotifyConfig)


class WaitNode(NodeBase):
    type: Literal["wait"]
    config: WaitConfig = Field(default_factory=WaitConfig)


class SubWorkflowNode(NodeBase):
    type: Literal["sub_workflow"]
    config: SubWorkflowConfig = Field(default_factory=SubWorkflowConfig)


class EndNode(NodeBase):
    type: Literal["end"]
    config: EndConfig = Field(default_factory=EndConfig)


Node = Annotated[
    Union[
        TriggerNode, ConditionNode, ApprovalNode, TaskNode, FormNode, ActionNode, NotifyNode, WaitNode,
        SubWorkflowNode, EndNode,
    ],
    Field(discriminator="type"),
]


class Edge(Part):
    id: PartId
    source: PartId
    port: PartId = "next"
    target: PartId
    # an edge that leads back must say how often it may be taken in one
    # instance: a loop without one never has to end. A step that would take it
    # once more fails, and the instance stops there with that as its reason
    max_passes: Optional[int] = Field(default=None, ge=1, le=MAX_PASSES)


def output_ports(node: Any) -> list[str]:
    """The ways out of a node, each needing one edge."""
    if node.type == "end":
        return []
    if node.type == "condition":
        return [*(b.id for b in node.config.branches), "default"]
    if node.type == "approval":
        return ["approved"] if node.config.on_reject == "return" else ["approved", "rejected"]
    if node.type == "wait" and node.config.event and (node.config.duration or node.config.until is not None):
        return ["next", "timeout"]
    return ["next"]


class WorkflowDocument(Document):
    # 1.1 joins 1.0 here and doesn't replace it: stored documents keep theirs
    schema_: Literal["workflow/1.0"] = Field(default=SCHEMA, alias="schema")
    nodes: list[Node] = Field(default=[], max_length=MAX_NODES)
    edges: list[Edge] = Field(default=[], max_length=MAX_EDGES)

    @model_validator(mode="after")
    def _ids(self):
        nodes = [n.id for n in self.nodes]
        edges = [e.id for e in self.edges]
        for what, ids in (("node", nodes), ("edge", edges)):
            twice = next((i for i in ids if ids.count(i) > 1), None)
            if twice is not None:
                raise PydanticCustomError("duplicate_id", "Two {what}s have the id {id}", {"what": what, "id": twice})
        known = set(nodes)
        for edge in self.edges:
            for end in (edge.source, edge.target):
                if end not in known:
                    raise PydanticCustomError(
                        "unknown_node", "Edge {edge} joins a node that isn't there: {id}", {"edge": edge.id, "id": end}
                    )
        return self
