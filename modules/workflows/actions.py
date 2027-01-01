"""What a workflow does by itself (E3.4).

An action is a function of the step and its settings. It returns what the
audit log keeps about it: ids and counts, nothing anybody wrote. It works in
the step's transaction and must not commit. A new type of action is a config
class in document.py's ActionConfig and a function here:

    @action("submission.archive")
    def archive(step, config): ...
"""

from typing import Any, Callable

from modules.forms.logic import OTHER
from modules.forms.service import as_answered
from modules.notifications import service as notifications
from modules.submissions import repository as submissions_repository
from modules.submissions import service as submissions_service

from . import context, people, repository, table_repository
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


@action("submission.set_review_status")
def set_review_status(step: Step, config: SetReviewStatus) -> dict[str, Any]:
    """Without a reason: what an approver wrote is for those the workflow asks,
    and everyone who reviews the form would read it here."""
    submission, wanted = step.submission, config.status
    if wanted is None:
        raise StepFailed("status_missing")
    if submission.status not in submissions_service.FINALIZED:
        raise StepFailed("submission_not_finalized")
    now = submission.review_status
    if now == wanted:
        return {"status": wanted, "changed": False}
    # Any status may follow any other, unlike when a person changes it: the
    # workflow is the review, and what somebody decided by hand doesn't stop it
    submissions_service.apply_review_status(
        step.db, submission, status=wanted, workflow_instance_id=step.instance.id,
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
    """An answer a parameter takes as it is, {"var": "q.<key>"} or of a form
    step, in the respondent's words. Rules see a stand-in for an "Other" answer
    and numbers for a grid's rows; one that works something out keeps what it
    made."""
    path = rule.get("var") if isinstance(rule, dict) else None
    ref = context.parse_ref(path) if isinstance(path, str) else None
    if ref is None or ref.root not in ("q", "forms") or ref.row is not None or value is None:
        return value
    submission, key = (
        (step.submission, ref.name) if ref.root == "q" else (step.form_submissions[ref.name], ref.key)
    )
    if isinstance(value, dict):
        field = next(f for f in as_answered(submission).fields if f.key == key)
        rows = field.config["rows"]
        return {rows[int(i)]: columns for i, columns in value.items()}
    if value == OTHER or (isinstance(value, list) and OTHER in value):
        field = next(f for f in as_answered(submission).fields if f.key == key)
        return submission.answers[str(field.id)]
    return value


def _asked_above(step: Step) -> set[Optional[int]]:
    """Who the responses of the form steps of the runs above this one are about:
    its fields can be made of any of them, whatever became of their form."""
    about, parent_id = set(), step.instance.parent_id
    while parent_id is not None:
        parent = repository.get_instance(step.db, parent_id, step.instance.organisation_id)
        if parent is None:
            break
        for decision in (parent.decisions or {}).values():
            if decision.get("submission_id") is not None:
                sent = submissions_repository.get_submission(step.db, decision["submission_id"])
                about.add(sent.subject_employee_id if sent is not None else None)
        parent_id = parent.parent_id
    return about


def _quoted_about(step: Step, config: NotifyConfig) -> set[int]:
    """Who the responses that the message quotes are about, besides its own: of
    form steps, and those in the rows of data tables."""
    paths = [path for rule in config.params.values() for path in context.paths(rule)]
    refs = [context.parse_ref(path) for path in paths if path]
    steps = {ref.name for ref in refs if ref is not None and ref.root == "forms"}
    about = set()
    if steps:
        about |= {sent.subject_employee_id for node_id, sent in step.form_submissions.items() if node_id in steps}
    if any(path is None or path.startswith("fields.") for path in paths):
        about |= _asked_above(step)
    at = {step.row_of(ref) for ref in refs if ref is not None and ref.root == "rows"} - {None}
    found_by = {ref.name for ref in refs if ref is not None and ref.root == "rows"} & step.table_rows.keys()
    given = step.instance.parent_id is not None and any(path is None or path.startswith("fields.") for path in paths)
    if found_by or given:
        organisation_id = step.instance.organisation_id
        about |= table_repository.subjects_behind(
            step.db, organisation_id, row_ids={row_id for _, row_id in at},
            fields_of=step.instance.id if given else None,
            submission_ids={
                i for node_id in found_by
                for i in table_repository.found_by(step.db, step.table_rows[node_id].id, organisation_id)
            } - {step.instance.submission_id},
        )
    return about - {None}


@action("notify")
def notify(step: Step, config: NotifyConfig) -> dict[str, Any]:
    """Nobody to tell doesn't stop the workflow: it goes on, with 0 recorded."""
    # checked on publishing too. A security message sent by a workflow would
    # pass for the app's own
    if config.template not in WORKFLOW_TEMPLATES:
        raise StepFailed("template_unknown")
    organisation_id = step.instance.organisation_id
    if any(path is not None and path.startswith("rows.") for rule in config.params.values() for path in context.paths(rule)):
        # no row is erased between reading it here and the message having what it said
        table_repository.hold_table_work(step.db, organisation_id)
    recipients = people.resolve_all(
        step.db, config.recipients, step.data, organisation_id=organisation_id, also_about=_quoted_about(step, config),
    )
    if not recipients:
        return {"recipients": 0}
    params = {name: as_text(_readable(step, rule, step.value(rule)))[:MAX_PARAM] for name, rule in config.params.items()}
    # Retention finds the messages of a response by this (modules/retention).
    # Last, so that no parameter of the node takes its place; no template shows it
    if step.instance.submission_id is not None:
        params["submission_id"] = step.instance.submission_id
    # and by these, when it quotes other responses
    from .tables import behind  # imports this module

    quoted = {i for rule in config.params.values() for i in behind(step, rule)}
    if quoted:
        params["quoted_submission_ids"] = [str(i) for i in sorted(quoted)]
    in_app, deliveries = notifications.notify(
        step.db, organisation_id=organisation_id, recipient_ids=recipients, template=config.template,
        params=params, channels=config.channels,
    )
    return {"recipients": len(recipients), "in_app": len(in_app), "deliveries": len(deliveries)}
