"""Outbox handlers of workflows, registered through common.events.registry: an
event about a response starts workflows (T3.4.1), ends the form step it
answers and wakes those that wait for it (E4.1).

Each works in a session of its own, held to the event's organisation by
row-level security, and commits there, not in the relay's transaction. If the
process stops before the relay notes the event as handled, it runs again: an
instance that is already there isn't made twice (its unique key), and a task
that is done or an instance that has gone on is left alone.
"""

from typing import Callable

import db as database
from common.events.registry import handler
from modules.submissions import repository as submissions_repository
from modules.workflow_tasks import service as tasks_service

from . import engine, repository, triggers, waits
from .document import WorkflowDocument
from .steps import record, take, wake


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


def _finish_forms(db, event) -> None:
    tasks_service.finish_form(db, event.aggregate_id, event.organisation_id, source=event.event_type)


def _wake_waiting(db, event) -> None:
    """Has those that wait for this look again. The response is held, so what
    is read of it is what they will read."""
    submissions_repository.lock_submission(db, event.aggregate_id)
    submission = submissions_repository.get_submission(db, event.aggregate_id)
    if submission is None:
        return
    for instance in repository.lock_waiting_of_response(db, event.aggregate_id, event.organisation_id):
        node = next(n for n in instance.version.document["nodes"] if n["id"] == instance.current_node_id)
        wanted = node["config"].get("event") if node["type"] == "wait" else None
        if wanted is not None and waits.has_happened(wanted, submission):
            wake(instance, engine._now())


def _in_its_organisation(work: Callable) -> Callable:
    """`work` as a handler: in its own session, and with the kind of an error
    only, as in start_workflows."""
    def handle(_relay_db, event) -> None:
        if event.organisation_id is None or event.aggregate_type != "submission":
            return
        try:
            with database.organisation_session(event.organisation_id) as db:
                repository.limit_waits(db)
                work(db, event)
                db.commit()
        except Exception as exc:
            raise RuntimeError(f"workflows not moved on: {type(exc).__name__}") from None

    return handle


for _event_type in triggers.EVENTS:
    handler(_event_type, "workflows.start")(start_workflows)
for _event_type in ("submission.submitted", "submission.late"):
    handler(_event_type, "workflows.answered")(_in_its_organisation(_finish_forms))
# an edit can make the score final too, and says only that
for _event_type in ("submission.graded", "submission.edited", "submission.status_changed"):
    handler(_event_type, "workflows.wake")(_in_its_organisation(_wake_waiting))
