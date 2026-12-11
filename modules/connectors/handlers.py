"""Outbox handlers for connectors (registered through common.events.registry)."""

from common.events.registry import handler

from . import service


def queue_response(db, event) -> None:
    """Queues a finished customer response for the organisation's connections.
    Runs once per event in the relay's transaction; sending is the
    connectors.deliver job's, so a slow or down outside system never holds
    the relay."""
    service.enqueue_response(db, organisation_id=event.organisation_id, submission_id=int(event.payload["submission_id"]))


handler("submission.submitted", "connectors.queue_response")(queue_response)
handler("submission.late", "connectors.queue_response")(queue_response)
