"""Outbox handler that starts workflows (T3.4.1), registered through
common.events.registry.

It works in a session of its own, held to the event's organisation by
row-level security, and commits there, not in the relay's transaction. If the
process stops before the relay notes the event as handled, it runs again: an
instance that is already there isn't made twice (its unique key).
"""

import db as database
from common.events.registry import handler
from modules.submissions import repository as submissions_repository

from . import repository, triggers
from .document import WorkflowDocument
from .steps import record, take


def _start(db, match: triggers.Match, event) -> bool:
    """Creates the instance, standing at the node after its trigger. False if
    the response already has one of this workflow."""
    document = WorkflowDocument.model_validate(match.version.document)
    trigger = next(n for n in document.nodes if n.type == "trigger")
    edge, passes = take(document, trigger.id, "next", {})
    instance = repository.add_instance(
        db, organisation_id=event.organisation_id, workflow_id=match.workflow.id, version_id=match.version.id,
        submission_id=match.submission.id, requester_id=match.requester_id, unit_id=match.unit_id,
        event_id=event.id, current_node_id=edge.target, fields=match.fields, passes=passes,
    )
    if instance is None:
        return False
    record(
        db, instance, "workflow.instance_started", source=event.event_type, event_id=event.id,
        node=trigger.id, node_type="trigger",
    )
    db.flush()
    return True


def _start_all(event) -> dict[int, str]:
    """Starts each matching workflow. Returns those that couldn't be, by
    workflow id, with the kind of error; the others are saved."""
    failed: dict[int, str] = {}
    with database.organisation_session(event.organisation_id) as db:
        repository.limit_waits(db)
        # held while its answers are read and copied into the instance: one
        # being anonymised or deleted right now is waited for, and read after
        if event.aggregate_type == "submission":
            submissions_repository.lock_submission(db, event.aggregate_id)
        for match in triggers.matching(db, event):
            workflow_id = match.workflow.id
            try:
                with db.begin_nested():
                    _start(db, match, event)
            except Exception as exc:
                failed[workflow_id] = type(exc).__name__
        db.commit()
    return failed


def start_workflows(_relay_db, event) -> None:
    """One instance per live workflow that waits for this event. Any that
    can't be created is tried again by the relay."""
    if event.organisation_id is None:
        return
    # the relay logs and keeps the message of what is raised here, so it has
    # the kind of error only: a database error's text can quote an answer
    try:
        failed = _start_all(event)
    except Exception as exc:
        raise RuntimeError(f"no workflow started: {type(exc).__name__}") from None
    if failed:
        raise RuntimeError(f"workflows not started: {failed}")


for _event_type in triggers.EVENTS:
    handler(_event_type, "workflows.start")(start_workflows)
