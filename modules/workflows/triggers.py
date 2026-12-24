"""Which workflows an event starts (E3.3). Read-only: handlers.py creates
their instances."""

from dataclasses import dataclass
from typing import Any, Optional, get_args

from loguru import logger
from sqlalchemy.orm import Session

from common.services.rules import evaluate, truthy
from modules.events.model import OutboxEvent
from modules.submissions import repository as submissions_repository
from modules.submissions.model import Submission

from . import context, repository
from .document import TriggerEvent, TriggerNode, WorkflowDocument
from .model import Workflow, WorkflowVersion

EVENTS = get_args(TriggerEvent)


@dataclass(frozen=True)
class Match:
    workflow: Workflow
    version: WorkflowVersion
    submission: Submission
    fields: dict[str, Any]
    # None when nobody may be told who sent it
    requester_id: Optional[int] = None
    unit_id: Optional[int] = None  # the unit it counts for


def _skipped(workflow: Workflow, version: WorkflowVersion, exc: Exception) -> None:
    # the kind of error only: its text can quote an answer
    logger.warning("workflow {} version {} skipped: {}", workflow.id, version.number, type(exc).__name__)


def _trigger(document: dict) -> Optional[TriggerNode]:
    nodes = WorkflowDocument.model_validate(document).nodes
    return next((n for n in nodes if n.type == "trigger"), None)


def matching(db: Session, event: OutboxEvent) -> list[Match]:
    """The live workflows of the event's organisation whose published trigger
    waits for this event on this form and whose filter holds, each with its
    mapped fields. A workflow that can't be read or worked out is skipped, so
    it doesn't stop the others."""
    organisation_id = event.organisation_id
    if organisation_id is None or event.aggregate_type != "submission" or event.event_type not in EVENTS:
        return []

    waiting: list[tuple[Workflow, WorkflowVersion, TriggerNode]] = []
    for workflow, version in repository.live_versions(db, organisation_id):
        try:
            trigger = _trigger(version.document)
        except Exception as exc:
            _skipped(workflow, version, exc)
            continue
        if trigger is not None and event.event_type in trigger.config.events:
            waiting.append((workflow, version, trigger))
    if not waiting:
        return []

    submission = submissions_repository.get_submission(db, event.aggregate_id)
    if submission is None or submission.form is None or submission.form.organisation_id != organisation_id:
        return []
    waiting = [w for w in waiting if w[2].config.form_id == submission.form_id]
    if not waiting:
        return []

    data = context.build(db, submission, organisation_id=organisation_id)
    matches: list[Match] = []
    for workflow, version, trigger in waiting:
        config = trigger.config
        try:
            if config.filter is not None and not truthy(evaluate(config.filter, data)):
                continue
            fields = {name: evaluate(rule, data) for name, rule in config.fields.items()}
        except Exception as exc:
            _skipped(workflow, version, exc)
            continue
        matches.append(Match(
            workflow, version, submission, fields, requester_id=data["requester"]["id"], unit_id=data["unit"]["id"],
        ))
    return matches
