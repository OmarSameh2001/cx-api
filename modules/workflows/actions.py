"""What a workflow does by itself (E3.4).

An action is a function of the step and its settings. It returns what the
audit log keeps about it: ids and counts, nothing anybody wrote. It works in
the step's transaction and must not commit. A new type of action is a config
class in document.py's ActionConfig and a function here:

    @action("submission.archive")
    def archive(step, config): ...
"""

from typing import Any, Callable, Optional

from modules.forms.logic import OTHER
from modules.forms.service import as_answered
from modules.notifications import service as notifications
from modules.submissions import service as submissions_service

from . import context, people
from .checks import WORKFLOW_TEMPLATES
from .document import NotifyConfig, SetReviewStatus
from .steps import Step, StepFailed

Action = Callable[[Step, Any], dict[str, Any]]

ACTIONS: dict[str, Action] = {}
# a long answer in a message is cut here
MAX_PARAM = 2000


def action(name: str) -> Callable[[Action], Action]:
    def register(fn: Action) -> Action:
        ACTIONS[name] = fn
        return fn

    return register


def run(step: Step, config: Any) -> dict[str, Any]:
    fn = ACTIONS.get(config.action) if config is not None else None
    if fn is None:
        raise StepFailed("action_unknown")
    return {"action": config.action, **fn(step, config)}


# --- the review status -----------------------------------------------------------


def _rejection_comment(decisions: dict[str, Any]) -> Optional[str]:
    """What the last person who rejected wrote."""
    rejected = [d for d in decisions.values() if d.get("outcome") == "rejected"]
    last = max(rejected, key=lambda d: d.get("at") or "", default={})
    return last.get("comment") or None


@action("submission.set_review_status")
def set_review_status(step: Step, config: SetReviewStatus) -> dict[str, Any]:
    submission, wanted = step.submission, config.status
    if wanted is None:
        raise StepFailed("status_missing")
    if submission.status not in submissions_service.FINALIZED:
        raise StepFailed("submission_not_finalized")
    now = submission.review_status
    if now == wanted:
        return {"status": wanted, "changed": False}
    # one nobody reviews may go straight to any status: the workflow is its
    # review. Otherwise the moves a person may make
    if now is not None and wanted not in submissions_service.REVIEW_MOVES[now]:
        raise StepFailed("review_move")
    submissions_service.apply_review_status(
        step.db, submission, status=wanted, workflow_instance_id=step.instance.id,
        reason=_rejection_comment(step.instance.decisions) if wanted == "rejected" else None,
    )
    return {"status": wanted, "changed": True}


# --- messages --------------------------------------------------------------------


def as_text(value: Any) -> str:
    """A rule's result as it reads in a message."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, dict):  # a grid's rows
        return ", ".join(f"{k}: {as_text(v)}" for k, v in value.items())
    if isinstance(value, list):
        return ", ".join(as_text(v) for v in value)
    return str(value)


def _readable(step: Step, rule: Any, value: Any) -> Any:
    """An answer a parameter takes as it is, {"var": "q.<key>"}, in the
    respondent's words. Rules see a stand-in for an "Other" answer and numbers
    for a grid's rows; one that works something out keeps what it made."""
    path = rule.get("var") if isinstance(rule, dict) else None
    ref = context.parse_ref(path) if isinstance(path, str) else None
    if ref is None or ref.root != "q" or ref.row is not None:
        return value
    if isinstance(value, dict):
        field = next(f for f in as_answered(step.submission).fields if f.key == ref.name)
        rows = field.config["rows"]
        return {rows[int(i)]: columns for i, columns in value.items()}
    if value == OTHER or (isinstance(value, list) and OTHER in value):
        field = next(f for f in as_answered(step.submission).fields if f.key == ref.name)
        return step.submission.answers[str(field.id)]
    return value


@action("notify")
def notify(step: Step, config: NotifyConfig) -> dict[str, Any]:
    """Nobody to tell doesn't stop the workflow: it goes on, with 0 recorded."""
    # checked on publishing too. A security message sent by a workflow would
    # pass for the app's own
    if config.template not in WORKFLOW_TEMPLATES:
        raise StepFailed("template_unknown")
    organisation_id = step.instance.organisation_id
    recipients = people.resolve_all(step.db, config.recipients, step.data, organisation_id=organisation_id)
    if not recipients:
        return {"recipients": 0}
    params = {name: as_text(_readable(step, rule, step.value(rule)))[:MAX_PARAM] for name, rule in config.params.items()}
    # Retention finds the messages of a response by this (modules/retention).
    # Last, so that no parameter of the node takes its place; no template shows it
    if step.instance.submission_id is not None:
        params["submission_id"] = step.instance.submission_id
    in_app, deliveries = notifications.notify(
        step.db, organisation_id=organisation_id, recipient_ids=recipients, template=config.template,
        params=params, channels=config.channels,
    )
    return {"recipients": len(recipients), "in_app": len(in_app), "deliveries": len(deliveries)}
