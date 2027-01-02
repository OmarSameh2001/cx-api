"""Outbox handlers of dashboards, registered through common.events.registry:
what changes the numbers of a chart clears the answers kept for it (cache.py).
The change was committed with its event, so a cleared answer is worked out on it."""

from common.events.registry import handler

from . import cache

CLEARS = (
    "submission.submitted", "submission.late", "submission.graded", "submission.edited", "submission.status_changed",
    "form.published", "sla.breached", "workflow.step_finished",
)


def clear_answers(_db, event) -> None:
    if event.organisation_id is not None:
        cache.clear(event.organisation_id)


for _event_type in CLEARS:
    handler(_event_type)(clear_answers)
