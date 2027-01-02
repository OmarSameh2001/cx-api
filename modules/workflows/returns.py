"""Tasks that go back when a delegation is over (E4.2): its time has passed,
somebody ended it, it went with its delegate, or the delegate was deactivated. The delegate then loses the
task and the response it opened, and whoever it was for has it again, and is
told. Its deadline, reminder and pause stay as they are.

Run with the deadline job, in the same way: one transaction per instance, in
its organisation's own session, with the engine's locks in the engine's order.
One that fails doesn't stop the others and is tried again in the next run.
"""

import time
from datetime import datetime, timezone

from loguru import logger
from sqlalchemy.orm import Session

import db as database
from config import WorkflowsEnv as Env
from modules.delegations import repository as delegations_repository
from modules.employees import repository as employees_repository
from modules.submissions import repository as submissions_repository
from modules.submissions import service as submissions_service
from modules.workflow_tasks import repository as tasks_repository
from modules.workflow_tasks.model import WorkflowTask

from . import messages, repository
from .engine import undo
from .model import WorkflowInstance
from .steps import announce, record, step_at

RETURNED, SKIPPED, FAILED = "returned", "skipped", "failed"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _is_sent(db: Session, task: WorkflowTask) -> bool:
    """The form it asks for was sent: the next run of the relay closes it
    (workflow_tasks.service.finish_form)."""
    return task.kind == "form" and task.answer_submission_id is not None and (
        submissions_repository.lock_status(db, task.answer_submission_id) in submissions_service.FINALIZED
    )


def _give_back(task: WorkflowTask) -> None:
    task.assignee_id, task.delegated_from_id, task.delegation_id = task.delegated_from_id, None, None
    task.claimed_at = task.answer_submission_id = None  # what the delegate began to write is theirs


def _tell(db: Session, instance: WorkflowInstance, tasks: list[WorkflowTask]) -> None:
    """Tells those who have them again. When that fails, they still have them."""
    db.flush()
    try:
        with db.begin_nested():
            for task in tasks:
                messages.handed_over(step_at(db, instance, task.node_id), task)
    except Exception as exc:
        logger.warning("workflow instance {}: nobody was told of what came back ({})", instance.id, type(exc).__name__)


def _handle(db: Session, instance_id: int, organisation_id: int) -> str:
    """What has to go back in one instance, in one transaction."""
    repository.limit_waits(db)
    instance = repository.get_instance(db, instance_id, organisation_id)
    if instance is not None:
        if instance.submission_id is not None:
            submissions_repository.lock_submission(db, instance.submission_id)
        instance = repository.lock_waiting_instance(db, instance_id, organisation_id)
    tasks = []
    if instance is not None and instance.round is not None:
        tasks = tasks_repository.round_tasks(db, instance_id, organisation_id, instance.round)
    delegated = [t for t in tasks if t.status == "open" and t.delegated_from_id is not None]
    held = delegations_repository.still_held(
        db, {t.delegation_id for t in delegated if t.delegation_id is not None}, organisation_id, now=_now(),
    )
    active = employees_repository.active_ids_in_organisation(
        db, sorted({t.assignee_id for t in delegated if t.assignee_id is not None}), organisation_id
    ) if delegated else set()
    over = [
        t for t in delegated if (t.delegation_id not in held or t.assignee_id not in active) and not _is_sent(db, t)
    ]
    if not over:
        db.rollback()
        return SKIPPED
    for task in over:
        before, delegation_id = task.assignee_id, task.delegation_id
        _give_back(task)
        record(
            db, instance, "workflow.task_undelegated", task_id=task.id, node=task.node_id, from_employee=before,
            to_employee=task.assignee_id, delegation_id=delegation_id,
        )
    _tell(db, instance, over)
    announce(db, instance)
    db.commit()
    return RETURNED


def due(db: Session) -> list[tuple[int, int]]:
    """The instances with a task to give back, as (id, organisation id). `db`
    is the job's system session, used for nothing else."""
    return tasks_repository.delegations_over(db, now=_now(), limit=Env.WORKFLOWS_DEADLINE_BATCH_SIZE)


def run(instances: list[tuple[int, int]]) -> dict[str, int]:
    """Handles these until the time is up; what is left is due in the next run."""
    started = time.monotonic()
    counts = {RETURNED: 0, SKIPPED: 0, FAILED: 0}
    for instance_id, organisation_id in instances:
        if time.monotonic() - started > Env.WORKFLOWS_DEADLINE_MAX_SECONDS:
            break
        try:
            with database.organisation_session(organisation_id) as db:
                try:
                    status = _handle(db, instance_id, organisation_id)
                except Exception:
                    undo(db)
                    raise
        except Exception as exc:
            # never the error's text: it can quote an answer
            logger.error("workflow instance {}: its tasks couldn't go back ({})", instance_id, type(exc).__name__)
            status = FAILED
        counts[status] += 1
    return counts
