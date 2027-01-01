"""What a workflow tells people by itself (T3.6.5, T3.6.6): that something is
theirs to do, reminders, escalations, and how their request ended.

Each goes out on the channels of its node, in the step's transaction. They
name the step, the form and the deadline: never an answer, a comment or who
sent the response. The one exception is the sender, who is told why it was
rejected. Nobody to tell is not an error.

Slack and Teams are the organisation's own channel, which many people read:
one post there each time, however many people are asked.
"""

from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from modules.employees import repository as employees_repository
from modules.notifications import repository as notifications_repository
from modules.notifications import service as notifications
from modules.submissions import repository as submissions_repository
from modules.workflow_tasks import repository as tasks_repository
from modules.workflow_tasks.model import WorkflowTask

from . import context
from .model import WorkflowInstance
from .steps import Step

SHARED_CHANNELS = ("slack", "teams")
# where a requester finds what they sent
OWN_RESPONSES = "/submissions/mine"
# where an admin finds the runs that stopped
RUNS = "/workflow/runs"

# the people told together, and the link they get
Group = tuple[list[int], Optional[str]]
# for the audit log: how many people, and what was made to send
Sent = dict[str, int]


def task_link(task: Optional[WorkflowTask] = None) -> str:
    """A task, or without one the inbox: a post that many read can't link to
    one person's task."""
    return f"/tasks/{task.id}" if task is not None else "/tasks"


def _params(step: Step, due_at: Optional[datetime]) -> dict[str, Any]:
    instance = step.instance
    name = step.node.name or tasks_repository.workflow_name(step.db, instance.workflow_id, instance.organisation_id)
    of_response = instance.submission_id is not None
    params: dict[str, Any] = {"step": name, "form": step.submission.form.name if of_response else name}
    if due_at is not None:
        params["due"] = due_at.astimezone(ZoneInfo(step.calendar.timezone)).strftime("%Y-%m-%d %H:%M")
    if of_response:
        # retention finds the messages of a response by it (modules/retention)
        params["submission_id"] = instance.submission_id
    return params


def _tell(
    step: Step, template: str, groups: list[Group], *, due_at: Optional[datetime] = None,
    post: Optional[str] = None, post_link: Optional[str] = task_link(), only_direct: bool = False,
    alert: bool = False, personal: Optional[dict[str, Any]] = None,
) -> Sent:
    """Tells each person once, with the link of the first group they are in,
    and the organisation's channel once, with `post` when that needs another
    template. `alert`: the channel hears of it even with nobody to tell.
    `personal`: what only the people are told, never the channel."""
    channels = step.node.config.channels
    direct = [c for c in channels if c not in SHARED_CHANNELS]
    shared = [] if only_direct else [c for c in channels if c in SHARED_CHANNELS]
    told: dict[int, None] = {}
    sent = {"recipients": 0, "in_app": 0, "deliveries": 0}
    if not (direct or shared) or not (any(ids for ids, _ in groups) or (alert and shared)):
        return sent
    shown, organisation_id = _params(step, due_at), step.instance.organisation_id

    def notify(
        ids: list[int], template: str, link: Optional[str], channels: list[str], params: dict[str, Any], **more: Any
    ) -> None:
        in_app, deliveries = notifications.notify(
            step.db, organisation_id=organisation_id, recipient_ids=ids, template=template, params=params,
            link=link, channels=channels, **more,
        )
        sent["in_app"] += len(in_app)
        sent["deliveries"] += len(deliveries)

    for ids, link in groups:
        new = [i for i in dict.fromkeys(ids) if i not in told]
        told.update(dict.fromkeys(new))
        if new and direct:
            notify(new, template, link, direct, {**(personal or {}), **shown})
    if shared:
        notify(list(told), post or template, post_link, shared, shown, without_people=alert)
    return {**sent, "recipients": len(told)}


def _whose(step: Step, tasks: list[WorkflowTask]) -> list[Group]:
    """Who each task waits for: its assignee, or whoever holds its role in the
    unit, but not to approve what they sent. Nor who the response is about,
    unless it is theirs as its sender."""
    organisation_id = step.instance.organisation_id
    assigned = [t.assignee_id for t in tasks if t.assignee_id is not None]
    active = employees_repository.active_ids_in_organisation(step.db, assigned, organisation_id) if assigned else set()
    subject = step.submission.subject_employee_id if step.instance.submission_id is not None else None
    groups: list[Group] = []
    for task in tasks:
        ids: list[int] = []
        if task.assignee_id is not None:
            ids = [task.assignee_id] if task.assignee_id in active else []
        elif task.role_id is not None and task.unit_id is not None:
            ids = employees_repository.active_ids_with_role(
                step.db, role_id=task.role_id, unit_id=task.unit_id, organisation_id=organisation_id,
            )
            if task.kind == "approval":
                # None on an anonymous response: leaving its sender out would tell the others who it was
                requester = step.data["requester"]["id"]
                ids = [i for i in ids if i != requester]
        if not tasks_repository.is_senders(task):
            ids = [i for i in ids if i != subject]
        groups.append((ids, task_link(task)))
    return groups


# --- what is said ------------------------------------------------------------------
# `tasks` are open ones of the same round, so with the same deadline


def _due(task: WorkflowTask) -> Optional[datetime]:
    """When it is due; None while its clock stands still, as that will move."""
    return task.due_at if task.paused_at is None else None


def _new_task(task: WorkflowTask) -> str:
    kind = task.kind if task.kind in ("approval", "form") else "task"
    return f"workflow.{kind}_due" if _due(task) is not None else f"workflow.{kind}"


def asked(step: Step, tasks: list[WorkflowTask]) -> None:
    _tell(step, _new_task(tasks[0]), _whose(step, tasks), due_at=tasks[0].due_at)


def handed_over(step: Step, task: WorkflowTask) -> None:
    """An admin gave it to someone else, or it came back from a delegate: only they are told, as the
    organisation's channel heard of the step when it began."""
    _tell(step, _new_task(task), _whose(step, [task]), due_at=_due(task), only_direct=True)


def returned(step: Step, task: WorkflowTask) -> None:
    """To whoever sent the response, which is theirs to change now."""
    _tell(step, "workflow.returned", _whose(step, [task]))


def reminder(step: Step, tasks: list[WorkflowTask]) -> Sent:
    return _tell(step, "workflow.reminder", _whose(step, tasks), due_at=tasks[0].due_at)


def overdue(step: Step, tasks: list[WorkflowTask]) -> Sent:
    """When nobody who was asked is there any more, the channel is all that hears of it."""
    return _tell(step, "workflow.overdue", _whose(step, tasks), due_at=tasks[0].due_at, alert=True)


def escalated(step: Step, tasks: list[WorkflowTask], employee_ids: list[int]) -> Sent:
    """To those who should know: the task stays with whom it was, so it isn't
    in their inbox and they get no link."""
    return _tell(step, "workflow.escalated", [(employee_ids, None)], due_at=tasks[0].due_at)


def escalated_to(step: Step, task: WorkflowTask) -> Sent:
    """To the head who has it now; the channel only hears that it is late."""
    return _tell(
        step, "workflow.escalated_to_you", _whose(step, [task]), due_at=task.due_at, post="workflow.escalated",
    )


def stopped(db: Session, instance: WorkflowInstance, *, since: datetime) -> None:
    """To the organisation's admins and whoever published the version, that a
    run stopped: which workflow, at which step, and why in words, but not whom
    it looked for. Where the step could say who sent the response, not even
    that (context.hides_sender). Not to who the response is about, nor to those
    who heard since then that the workflow stops there for this."""
    organisation_id = instance.organisation_id
    submission = None
    if instance.submission_id is not None:
        submission = submissions_repository.get_submission(db, instance.submission_id)
    recipients = employees_repository.ids_who_mend_workflows(
        db, organisation_id, published_by=instance.version.published_by
    )
    if submission is not None:
        recipients = [i for i in recipients if i != submission.subject_employee_id]
    workflow = tasks_repository.workflow_name(db, instance.workflow_id, organisation_id)
    about = {
        "anonymous": submission is not None and context.is_anonymous(submission), "requester_id": instance.requester_id,
    }
    node_id = None if context.hides_sender(**about) else instance.error_node_id
    nodes = instance.version.document.get("nodes", [])
    # what tells one stop from another; the ids are in no text and no answer of the API
    alike = {
        "workflow_id": instance.workflow_id, "node_id": node_id,
        "run_error": context.told_error(instance.error, **about),
    }
    told = notifications_repository.told_since(
        db, organisation_id=organisation_id, employee_ids=recipients, template="workflow.stopped", since=since,
        params=alike,
    )
    recipients = [i for i in recipients if i not in told]
    params = {
        "workflow": workflow,
        "step": next((n.get("name") for n in nodes if n.get("id") == node_id), None) or workflow,
        **{name: value for name, value in alike.items() if value is not None},
    }
    if instance.submission_id is not None:
        params["submission_id"] = instance.submission_id  # as in _params
    notifications.notify(
        db, organisation_id=organisation_id, recipient_ids=recipients, template="workflow.stopped", params=params,
        link=RUNS, channels=["in_app", "email"],
    )


def outcome(step: Step) -> None:
    """To whoever sent the response, at an end node, with what the approver who
    rejected it wrote. "completed" tells nobody, and neither does the end of an
    anonymous response."""
    result = step.node.config.outcome
    if result == "completed" or not step.node.config.channels:
        return
    requester = step.data["requester"]["id"]
    if requester is None:
        return
    reason = tasks_repository.rejection_reason(step.instance.decisions) if result == "rejected" else None
    template = f"workflow.{result}"
    _tell(
        step, f"{template}_because" if reason else template, [([requester], OWN_RESPONSES)], post=template,
        post_link=None, personal={"reason": reason} if reason else None,
    )
