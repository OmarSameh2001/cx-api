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
from common.services.rules import RuleTimeout, evaluate
from modules.audit import service as audit
from modules.audit import chain
from modules.audit.model import AuditEvent
from modules.calendars import service as calendars_service
from modules.data_tables import repository as data_tables_repository
from modules.events import service as events
from modules.submissions import repository as submissions_repository
from modules.submissions.model import Submission

from . import context, table_repository
from .document import Edge, WorkflowDocument
from .model import WorkflowInstance, WorkflowTableRow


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
    # what rules have read of data tables: (table, row) -> its values
    _read_rows: dict[tuple[int, int], Optional[dict[str, Any]]] = dataclass_field(default_factory=dict, repr=False)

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

    @cached_property
    def table_rows(self) -> dict[str, WorkflowTableRow]:
        """Which row each of its table steps made, changed or found last."""
        return table_repository.current_rows(self.db, self.instance.id, self.instance.organisation_id)

    def _row(self, at: tuple[int, int]) -> Optional[dict[str, Any]]:
        if at not in self._read_rows:
            self._read_rows[at] = data_tables_repository.row_values(self.db, *at, self.instance.organisation_id)
        return self._read_rows[at]

    def row_of(self, ref: context.Ref) -> Optional[tuple[int, int]]:
        """The row that a rows.* path reads, as (table, row): the step's own, or
        the one its link names."""
        kept = self.table_rows.get(ref.name)
        if kept is None:
            return None
        if ref.linked is None:
            return kept.table_id, kept.row_id
        values = self._row((kept.table_id, kept.row_id))
        table = data_tables_repository.get_table(self.db, kept.table_id, self.instance.organisation_id)
        if values is None or table is None:
            return None
        link = next((c for c in table.definition["columns"] if c["key"] == ref.key and c["type"] == "link"), None)
        return (link["table_id"], values[ref.key]) if link is not None and ref.key in values else None

    def _table_values(self, refs: list[context.Ref]) -> dict[str, Any]:
        """What the rows.* paths read, where the rules look for it (context.with_links)."""
        rows: dict[str, Any] = {}
        linked: dict[str, Any] = {}
        for ref in refs:
            at = self.row_of(ref)
            values = self._row(at) if at is not None else None
            if values is None:
                continue
            if ref.linked is None:
                rows[ref.name] = {**values, "id": at[1]}
            else:
                linked.setdefault(ref.name, {})[ref.key] = {**values, "id": at[1]}
        return {"rows": rows, "linked": linked}

    def data_for(self, *rules: Any) -> dict[str, Any]:
        """`data`, with the answers of its form steps and the rows of its table
        steps when one of these rules reads them."""
        paths = [path for rule in rules for path in context.paths(rule) if path is not None]
        data = self.data
        if any(path.startswith("forms.") for path in paths):
            data = {**data, "forms": self._form_answers}
        refs = [ref for path in paths if path.startswith("rows.") and (ref := context.parse_ref(path)) is not None]
        return {**data, **self._table_values(refs)} if refs else data

    @cached_property
    def calendar(self) -> Calendar:
        """The response's unit's (E4.2a), as data["calendar"]: deadlines,
        waits and message times go by it. Without a response, or once it is
        gone, the organisation's: asking for it must not fail a step."""
        try:
            unit = context.unit_of(self.db, self.submission, self.instance.organisation_id)
        except StepFailed:
            unit = None
        return calendars_service.for_unit(self.db, self.instance.organisation_id, unit.id if unit else None)

    def value(self, rule: Any) -> Any:
        data = self.data_for(rule)  # outside the try: a database error is not the rule's
        try:
            return evaluate(context.with_links(rule), data)
        except RuleTimeout:
            raise
        except Exception:
            # the same rule on the same data fails the same way; its message
            # can quote an answer, so it isn't kept
            raise StepFailed("rule_failed") from None


def announce(db: Session, instance: WorkflowInstance) -> None:
    """An event, in the caller's transaction, for what is worked out from runs
    and their tasks (T4.7.6): a step is done, a task changed hands, or the run
    waits, ended, failed or was tried again."""
    events.emit(
        db, "workflow.step_finished", aggregate_type="workflow_instance", aggregate_id=instance.id,
        organisation_id=instance.organisation_id, payload={"workflow_id": instance.workflow_id},
    )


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
    event = audit.record(
        db, action, entity_type="workflow_instance", entity_id=instance.id,
        organisation_id=instance.organisation_id, **who,
        data={
            "source": source, "workflow_id": instance.workflow_id, "version": instance.version.number,
            "submission_id": instance.submission_id, **{k: v for k, v in data.items() if v is not None},
        },
    )
    # every caller holds the instance's row, or has just made it
    chain.link(event, instance)
    return event
