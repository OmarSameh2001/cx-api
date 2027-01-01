"""The deadline job (T3.6.4): reminders, and what happens when the time of a
step is up.

While its clock is paused (E4.2) an open task is left alone. Otherwise its
`timer_at` says when to look at it next: at its reminder, then
at its deadline, then never. The job finds the instances with a timer that is
due and handles each in one transaction: the tasks, the messages, the audit
log and the event are saved together with the timer that is moved on, or none
of them. A worker that is killed leaves the timer as it was, and the next run
does it all; once it is saved, no run does it again.

The locks are the engine's, in its order: the response, then the instance. So
a decision and a deadline at the same moment take turns, and whoever comes
second reads what the first left. An instance somebody holds is left for the
next run.

Everyone asked in one round has the same deadline, so their tasks are handled
as one step: one post on Slack, one `sla.breached`, one escalation.
"""

import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from loguru import logger
from sqlalchemy.orm import Session

import db as database
from config import WorkflowsEnv as Env
from modules.events import service as events
from modules.submissions import repository as submissions_repository
from modules.submissions import service as submissions_service
from modules.units import repository as units_repository
from modules.workflow_tasks import repository as tasks_repository
from modules.workflow_tasks.model import WorkflowTask

from . import approvals, context, messages, people, repository
from .engine import undo
from .steps import Step, StepFailed, record, step_at

# what became of an instance's timer
REMINDED, OVERDUE, SKIPPED, FAILED, BROKEN = "reminded", "overdue", "skipped", "failed", "broken"


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- the deadline has passed -----------------------------------------------------


def _why_not(step: Step, tasks: list[WorkflowTask], head: int) -> Optional[str]:
    """Why this head can't take the task over; None when they can."""
    if step.data["subject"]["id"] == head:
        # a task shows the answers: nobody is given those about themselves
        return "about_them"
    if any(approvals.has_seat(t, head) for t in tasks):
        return "already_asked"
    if step.data["requester"]["id"] == head:  # not known on an anonymous response, so nothing tells
        return "own_request"
    return None


def _head(step: Step, tasks: list[WorkflowTask]) -> tuple[Optional[int], Optional[str]]:
    """The head who takes the task over, or why nobody can: the same limits
    as when an admin gives it to someone (workflow_tasks.service.reassign).
    When the head of the unit can't, the head of the unit above it is meant,
    and so on up; the reason is the first one's."""
    approval = tasks[0].kind == "approval"
    if approval and context.is_anonymous(step.submission):
        # Nobody approves what they sent. Passing over a head who did would say
        # it was them, so here no head takes it over, whoever sent it
        return None, "anonymous_response"
    # retention takes out who has voted, so nobody can say whether a head did
    if any(t.status == "done" and tasks_repository.is_forgotten(t) for t in tasks):
        return None, "votes_unknown"
    rule, organisation_id = step.node.config.deadline.escalation.to, step.instance.organisation_id
    first: Optional[str] = None
    passed: set[int] = set()  # units can be in a loop
    while True:
        found = people.find(step.db, rule, step.data, organisation_id=organisation_id)
        head = found.employees[0] if found.employees else None
        reason = found.reason if head is None else _why_not(step, tasks, head)
        if reason is None:
            return head, None
        first = first or reason
        passed.add(found.unit_id)
        unit = units_repository.get_unit(step.db, found.unit_id) if found.unit_id is not None else None
        above = unit.parent_unit_id if unit is not None and unit.organisation_id == organisation_id else None
        if above is None or above in passed:
            return None, first
        rule = rule.model_copy(update={"unit_id": above})


def _reassign(step: Step, tasks: list[WorkflowTask], due: list[WorkflowTask], head: int) -> dict[str, Any]:
    """One task goes to the head; where any one of several people could have
    done it, the others are no longer asked."""
    task, before = due[0], due[0].assignee_id
    approvals.give(task, head, by=None)
    others = [t for t in tasks if t is not task and t.status == "open"]
    for other in others:
        other.status = "cancelled"
    record(
        step.db, step.instance, "workflow.task_reassigned", task_id=task.id, node=task.node_id, from_employee=before,
        to_employee=head,
    )
    return {**messages.escalated_to(step, task), "cancelled": len(others)}


def _escalate(step: Step, tasks: list[WorkflowTask], due: list[WorkflowTask]) -> dict[str, Any]:
    """What the audit log says of it. An escalation that isn't possible tells
    those asked instead."""
    escalation = step.node.config.deadline.escalation
    if escalation is None:
        return messages.overdue(step, due)
    if escalation.kind == "notify":
        to_tell = people.resolve_all(
            step.db, escalation.recipients, step.data, organisation_id=step.instance.organisation_id
        )
        if to_tell:
            return {"escalation": "notify", **messages.escalated(step, due, to_tell)}
        reason = "nobody_found"
    else:
        head, reason = _head(step, tasks)
        if head is not None:
            return {"escalation": "reassign", **_reassign(step, tasks, due, head)}
    return {"escalation": escalation.kind, "reason": reason, **messages.overdue(step, due)}


def _pass(step: Step, tasks: list[WorkflowTask], due: list[WorkflowTask], now: datetime) -> None:
    instance, due_at = step.instance, due[0].due_at.isoformat()
    for task in due:
        task.overdue_at, task.timer_at = now, None
    events.emit(
        step.db, "sla.breached", aggregate_type="workflow_instance", aggregate_id=instance.id,
        organisation_id=instance.organisation_id,
        payload={
            "workflow_id": instance.workflow_id, "submission_id": instance.submission_id, "node_id": step.node.id,
            "task_ids": [t.id for t in due], "due_at": due_at,
        },
    )
    done = _escalate(step, tasks, due)
    record(step.db, instance, "workflow.deadline_passed", node=step.node.id, due_at=due_at, tasks=len(due), **done)


def _remind(step: Step, due: list[WorkflowTask], now: datetime) -> None:
    for task in due:
        task.reminded_at, task.timer_at = now, task.due_at
    record(
        step.db, step.instance, "workflow.deadline_reminded", node=step.node.id, due_at=due[0].due_at.isoformat(),
        tasks=len(due), **messages.reminder(step, due),
    )


# --- one instance ----------------------------------------------------------------


def _is_answered(db: Session, tasks: list[WorkflowTask]) -> bool:
    """One of these form tasks was sent, which closes with the next run of the
    relay (workflow_tasks.service.finish_form)."""
    answers = [t.answer_submission_id for t in tasks if t.kind == "form" and t.answer_submission_id is not None]
    return any(submissions_repository.lock_status(db, i) in submissions_service.FINALIZED for i in answers)


def _handle(db: Session, instance_id: int, organisation_id: int) -> str:
    """What is due in one instance, in one transaction."""
    repository.limit_waits(db)
    instance = repository.get_instance(db, instance_id, organisation_id)
    if instance is not None:
        if instance.submission_id is not None:
            submissions_repository.lock_submission(db, instance.submission_id)
        instance = repository.lock_waiting_instance(db, instance_id, organisation_id)
    tasks = []
    if instance is not None and instance.round is not None:
        tasks = tasks_repository.round_tasks(db, instance_id, organisation_id, instance.round)
    now = _now()
    # as it is now that nobody else can change it, whatever the queue said
    due = [
        t for t in tasks
        if t.status == "open" and t.paused_at is None and t.timer_at is not None and t.timer_at <= now
    ]
    if not due or _is_answered(db, due):
        db.rollback()
        return SKIPPED
    step = step_at(db, instance, due[0].node_id)
    late = due[0].due_at <= now  # also when the reminder never went out: it is too late for one
    if late:
        _pass(step, tasks, due, now)
    else:
        _remind(step, due, now)
    db.commit()
    return OVERDUE if late else REMINDED


def _postpone(db: Session, instance_id: int, organisation_id: int) -> None:
    """Puts one that failed behind the others, in a transaction of its own."""
    repository.limit_waits(db)
    if repository.lock_waiting_instance(db, instance_id, organisation_id) is None:
        db.rollback()
        return
    now = _now()
    tasks_repository.postpone_timers(
        db, instance_id, organisation_id, now=now, until=now + timedelta(seconds=Env.WORKFLOWS_DEADLINE_RETRY_SECONDS),
    )
    db.commit()


# --- the job ---------------------------------------------------------------------


def due(db: Session) -> list[tuple[int, int]]:
    """The instances with a timer that is due, as (id, organisation id). `db`
    is the job's system session, used for nothing else."""
    return tasks_repository.due_timers(db, now=_now(), limit=Env.WORKFLOWS_DEADLINE_BATCH_SIZE)


def run(instances: list[tuple[int, int]]) -> dict[str, int]:
    """Handles these until the time is up; what is left is due in the next run."""
    started = time.monotonic()
    counts = {REMINDED: 0, OVERDUE: 0, SKIPPED: 0, FAILED: 0, BROKEN: 0}
    for instance_id, organisation_id in instances:
        if time.monotonic() - started > Env.WORKFLOWS_DEADLINE_MAX_SECONDS:
            break
        try:
            # one session each: an ordinary one can't move to another organisation
            with database.organisation_session(organisation_id) as db:
                try:
                    status = _handle(db, instance_id, organisation_id)
                except Exception as exc:
                    undo(db)
                    # never the error's text: it can quote an answer
                    reason = exc.code if isinstance(exc, StepFailed) else type(exc).__name__
                    logger.warning("workflow instance {}: its deadline couldn't be handled ({})", instance_id, reason)
                    status = FAILED
                    _postpone(db, instance_id, organisation_id)
        except Exception as exc:
            # not even that could be saved: it stays due
            logger.error("workflow instance {}: its deadline couldn't be saved: {}", instance_id, type(exc).__name__)
            status = BROKEN
        counts[status] += 1
    return counts
