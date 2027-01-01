"""What a step of a workflow works with (E3.4): the node being run, the
response, what rules read, and the ways a step can end. The engine
(engine.py) runs the steps, and actions.py and people.py are used by them.
"""

from dataclasses import dataclass, field as dataclass_field
from datetime import datetime
from functools import cached_property
from typing import Any, Optional, Union

from sqlalchemy.orm import Session

from common.services.business_time import Calendar
from common.services.rules import evaluate
from modules.audit import service as audit
from modules.audit.model import AuditEvent
from modules.calendars import service as calendars_service
from modules.submissions import repository as submissions_repository
from modules.submissions.model import Submission

from . import context
from .document import Edge, WorkflowDocument
from .model import WorkflowInstance


class StepFailed(Exception):
    """This step can't succeed however often it is tried: the instance fails
    at once with `code`. Any other exception is retried. `data` goes to the
    audit log with it: ids and codes only."""

    def __init__(self, code: str, data: Optional[dict[str, Any]] = None):
        super().__init__(code)
        self.code = code
        self.data = data or {}


# --- how a step ends -------------------------------------------------------------
# `data` goes to the audit log: ids and counts only, never an answer, a mapped
# value, a comment or who sent the response.


@dataclass(frozen=True)
class Go:
    """On to the next node, by this port."""
    port: str = "next"
    data: dict[str, Any] = dataclass_field(default_factory=dict)


@dataclass(frozen=True)
class Wait:
    """The instance stays at the node until something wakes it."""
    data: dict[str, Any] = dataclass_field(default_factory=dict)


@dataclass(frozen=True)
class End:
    outcome: str
    data: dict[str, Any] = dataclass_field(default_factory=dict)


@dataclass(frozen=True)
class Restart:
    """Back to the first step after the trigger, with these mapped fields: the
    requester changed the response, so nothing decided before still counts."""
    fields: dict[str, Any]
    data: dict[str, Any] = dataclass_field(default_factory=dict)


Result = Union[Go, Wait, End, Restart]


@dataclass
class Step:
    """One node being run, in the transaction that saves what it does. Nothing
    called from here may commit."""
    db: Session
    instance: WorkflowInstance
    node: Any  # one of document.Node

    @cached_property
    def submission(self) -> Submission:
        """The response as it is now. Loaded once per step."""
        found = None
        if self.instance.submission_id is not None:
            found = submissions_repository.get_submission(self.db, self.instance.submission_id)
        # row-level security already hides another organisation's
        if found is None or found.form is None or found.form.organisation_id != self.instance.organisation_id:
            raise StepFailed("submission_missing")
        return found

    @cached_property
    def data(self) -> dict[str, Any]:
        """What this node's rules read (context.py)."""
        return context.build(
            self.db, self.submission, organisation_id=self.instance.organisation_id,
            fields=self.instance.fields, decisions=self.instance.decisions,
        )

    @cached_property
    def form_submissions(self) -> dict[str, Submission]:
        """What was sent in its form steps so far, by node id. One that is gone,
        anonymised or anonymous now isn't among them."""
        found = {}
        for node_id, decision in (self.instance.decisions or {}).items():
            if decision.get("submission_id") is None:
                continue
            sent = submissions_repository.get_submission(self.db, decision["submission_id"])
            if (
                sent is not None and sent.form is not None and sent.anonymised_at is None
                and sent.form.organisation_id == self.instance.organisation_id and not context.is_anonymous(sent)
            ):
                found[node_id] = sent
        return found

    @cached_property
    def _form_answers(self) -> dict[str, dict[str, Any]]:
        return {node_id: context.answers_of(sent) for node_id, sent in self.form_submissions.items()}

    def data_for(self, *rules: Any) -> dict[str, Any]:
        """`data`, with the answers of its form steps when one of these rules
        reads them."""
        if any(path is not None and path.startswith("forms.") for rule in rules for path in context.paths(rule)):
            return {**self.data, "forms": self._form_answers}
        return self.data

    @cached_property
    def calendar(self) -> Calendar:
        return calendars_service.for_organisation(self.db, self.instance.organisation_id)

    def value(self, rule: Any) -> Any:
        data = self.data_for(rule)  # outside the try: a database error is not the rule's
        try:
            return evaluate(rule, data)
        except Exception:
            # the same rule on the same data fails the same way; its message
            # can quote an answer, so it isn't kept
            raise StepFailed("rule_failed") from None


def wake(instance: WorkflowInstance, now: datetime) -> None:
    """The engine takes its next step from here."""
    instance.status, instance.attempts, instance.available_at = "running", 0, now


def step_at(db: Session, instance: WorkflowInstance, node_id: str) -> Step:
    """One of the instance's nodes, to work with outside of the engine's run."""
    document = WorkflowDocument.model_validate(instance.version.document)
    node = next((n for n in document.nodes if n.id == node_id), None)
    if node is None:
        raise StepFailed("node_missing")
    return Step(db, instance, node)


# --- the way through the document ------------------------------------------------


def take(document: WorkflowDocument, node_id: str, port: str, passes: dict[str, int]) -> tuple[Edge, dict[str, int]]:
    """The edge that leaves the node by this port, and how often each edge has
    been taken once it is. One that has been taken max_passes times can't be
    taken again."""
    edge = next((e for e in document.edges if e.source == node_id and e.port == port), None)
    if edge is None:
        raise StepFailed("port_unconnected")
    times = passes.get(edge.id, 0) + 1
    if edge.max_passes is not None and times > edge.max_passes:
        raise StepFailed("max_passes")
    return edge, {**passes, edge.id: times}


# --- the audit log ---------------------------------------------------------------


def record(
    db: Session, instance: WorkflowInstance, action: str, /, *, source: str = "engine",
    actor_id: Optional[int] = None, **data: Any,
) -> AuditEvent:
    """An entry in the instance's history, in the caller's transaction. No
    actor unless a person did it (E3.5: a decision, a reassignment); it then
    has the address of their request too."""
    who = {"actor_id": actor_id} if actor_id is not None else {"actor_id": None, "ip": None}
    return audit.record(
        db, action, entity_type="workflow_instance", entity_id=instance.id,
        organisation_id=instance.organisation_id, **who,
        data={
            "source": source, "workflow_id": instance.workflow_id, "version": instance.version.number,
            "submission_id": instance.submission_id, **{k: v for k, v in data.items() if v is not None},
        },
    )
