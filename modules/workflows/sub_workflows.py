"""The sub_workflow node (T4.1.4): runs another workflow and waits for it.

The other one, the child, is an instance of its own for the same response, so
the response's locks, its retention and who may never see it hold for it too.
Its fields are the node's inputs, and nothing else of the parent reaches it.

When the child ends, the transaction that ends it wakes the parent with the
outcome as the node's decision. One that fails leaves the parent waiting:
retried, it goes on for both. One that is cancelled stops the parent
(workflow_instances.service).

The response's lock is held whenever two of a family are changed together, so
the order in which they are locked doesn't matter.
"""

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.orm import Session

from modules.workflow_tasks import repository as tasks_repository

from . import repository, table_repository, tables
from .document import MAX_DEPTH, MAX_FAMILY, Edge, WorkflowDocument
from .model import WorkflowInstance, WorkflowVersion
from .steps import Go, Result, Step, StepFailed, Wait, record, take, wake


def _now() -> datetime:
    return datetime.now(timezone.utc)


def startable(
    db: Session, workflow_id: Optional[int], organisation_id: int, *, form_id: Optional[int]
) -> tuple[WorkflowVersion, Edge, dict[str, int]]:
    """What runs for a response to this form, and its first edge, taken. What
    the check before publishing saw may have changed since: the version that is
    live now is what runs."""
    version = repository.live_version(db, workflow_id, organisation_id)
    if version is None:
        raise StepFailed("workflow_not_live")
    document = WorkflowDocument.model_validate(version.document)
    trigger = next(n for n in document.nodes if n.type == "trigger")
    if trigger.config.events:
        raise StepFailed("workflow_has_events")
    if trigger.config.form_id not in (None, form_id):
        raise StepFailed("workflow_other_form")
    return version, *take(document, trigger.id, "next", {})


def _start(step: Step) -> WorkflowInstance:
    parent, config = step.instance, step.node.config
    if parent.depth >= MAX_DEPTH:
        raise StepFailed("too_deep")
    if repository.family_size(step.db, parent) > MAX_FAMILY:
        raise StepFailed("too_many_started")
    version, edge, passes = startable(
        step.db, config.workflow_id, parent.organisation_id, form_id=step.submission.form_id
    )
    # before a row is read: none is erased between that and the child having what it said
    table_repository.hold_table_work(step.db, parent.organisation_id)
    child = repository.add_child(
        step.db, organisation_id=parent.organisation_id, workflow_id=version.workflow_id, version_id=version.id,
        submission_id=parent.submission_id, requester_id=parent.requester_id, unit_id=parent.unit_id,
        current_node_id=edge.target, fields={name: step.value(rule) for name, rule in config.inputs.items()},
        passes=passes, available_at=_now(), parent_id=parent.id, parent_step=parent.step_number + 1,
        depth=parent.depth + 1,
    )
    for name, rule in config.inputs.items():
        # whose answers it holds besides those of the response it is about, which it goes with
        table_repository.add_sources(
            step.db, child.organisation_id, name, tables.behind(step, rule), instance_id=child.id
        )
    record(
        step.db, child, "workflow.instance_started", node=_trigger_id(version), node_type="trigger",
        parent_instance_id=parent.id,
    )
    return child


def _trigger_id(version: WorkflowVersion) -> str:
    return next(n["id"] for n in version.document["nodes"] if n["type"] == "trigger")


def sub_workflow(step: Step) -> Result:
    # the step before this one started it, unless the parent has just come here
    child = repository.child_at(step.db, step.instance, step.instance.step_number)
    if child is None or child.status == "cancelled":
        child = _start(step)
    elif child.status == "completed":
        return Go(data={"child_id": child.id})
    return Wait({"child_id": child.id})


def finished(db: Session, child: WorkflowInstance) -> None:
    """The child has completed: its parent goes on with the outcome. No commit."""
    parent = repository.lock_instance(db, child.parent_id, child.organisation_id)
    if parent is None or parent.status != "waiting" or parent.step_number != child.parent_step:
        return
    reason = tasks_repository.rejection_reason(child.decisions) if child.outcome == "rejected" else None
    parent.decisions = {**(parent.decisions or {}), parent.current_node_id: {
        "outcome": child.outcome, "by": None, "comment": reason, "at": child.finished_at.isoformat(),
    }}
    wake(parent, _now())
