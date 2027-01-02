"""The step engine (E3.4): moves running instances from node to node.

One step is one node, in two transactions:

1. Claim: the instance's row is locked, the attempt counted and the row's
   available_at moved ahead by the lease, and that is committed. Other
   workers now leave it alone.
2. Run: the row is locked again, and if the claim still stands the node runs.
   What it does, the new position and the audit entries are committed
   together, or none of them.

So a worker that is killed leaves the instance where it was, and once the
lease is over another one runs the same step again. Its attempt was already
counted, so a step that keeps taking the worker down is given up on.

A step that raises leaves nothing behind either, and is retried with backoff.
After the last attempt, or at once for a StepFailed, the instance is failed
with a code and the node, and the organisation's admins are told (stop); from
there a person may retry it (modules/workflow_instances). A lock that isn't free in time and a connection the
server has closed (repository.limit_waits) are such errors too. The error's own text is never kept: it can quote an
answer.

Every node type but the trigger has an executor below. Every session here is an
ordinary one, held to the instance's organisation by row-level security; only
the queue is read with the job's system session.
"""

import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from loguru import logger
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

import db as database
from config import WorkflowsEnv as Env
from modules.submissions import repository as submissions_repository
from modules.workflow_tasks import repository as tasks_repository

from . import actions, approvals, conditions, messages, repository, sub_workflows, table_repository, waits
from . import tables as _tables  # noqa: F401  (registers its actions)
from .document import WorkflowDocument
from .model import WorkflowInstance
from .steps import End, Go, Restart, Result, Step, StepFailed, Wait, announce, record, take

# what became of an instance's step, besides the statuses
# a step of these is finished by people, and starts by asking them
ASKS_PEOPLE = ("approval", "task", "form")
RETRYING, SKIPPED, BROKEN = "retrying", "skipped", "broken"
# the conditions an instance remembers having passed, the last ones
MAX_ROUTE = 20
# each admin hears once in this time that a workflow stops at a node for a reason
ALERT_EVERY = timedelta(hours=1)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- node types ------------------------------------------------------------------

Executor = Callable[[Step], Result]
EXECUTORS: dict[str, Executor] = {}


def executor(node_type: str) -> Callable[[Executor], Executor]:
    """Registers what runs a node type."""
    def register(fn: Executor) -> Executor:
        EXECUTORS[node_type] = fn
        return fn

    return register


@executor("condition")
def _condition(step: Step) -> Result:
    # outside the try: a database error is retried
    data = step.data_for(*(b.when for b in step.node.config.branches))
    try:
        choice = conditions.choose(step.node, data)
    except Exception:
        raise StepFailed("rule_failed") from None
    # for "why routed here" (E3.5)
    step.instance.route = [*(step.instance.route or []), {"node": step.node.id, "port": choice.port}][-MAX_ROUTE:]
    return Go(choice.port, {"branch_index": choice.branch_index})


@executor("approval")
def _approval(step: Step) -> Result:
    return approvals.approval(step)


@executor("task")
def _task(step: Step) -> Result:
    return approvals.task(step)


@executor("form")
def _form(step: Step) -> Result:
    return approvals.form(step)


@executor("wait")
def _wait(step: Step) -> Result:
    return waits.wait(step)


@executor("sub_workflow")
def _sub_workflow(step: Step) -> Result:
    return sub_workflows.sub_workflow(step)


@executor("action")
def _action(step: Step) -> Result:
    return Go(data=actions.run(step, step.node.config.run))


@executor("notify")
def _notify(step: Step) -> Result:
    return Go(data=actions.notify(step, step.node.config))


@executor("end")
def _end(step: Step) -> Result:
    if step.instance.parent_id is None:  # else the workflow that started it says how it ended
        messages.outcome(step)
    return End(step.node.config.outcome)


# --- one step --------------------------------------------------------------------


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(60 * 2 ** (attempts - 1), Env.WORKFLOWS_RETRY_BACKOFF_MAX_SECONDS))


def _alert(db: Session, instance: WorkflowInstance) -> None:
    """Tells the admins that it stopped. When that fails, it has still stopped."""
    db.flush()
    try:
        with db.begin_nested():
            messages.stopped(db, instance, since=instance.finished_at - ALERT_EVERY)
    except Exception as exc:
        logger.warning("workflow instance {}: nobody was told that it stopped ({})", instance.id, type(exc).__name__)


def stop(
    db: Session, instance: WorkflowInstance, code: str, *, kind: Optional[str] = None, data: Optional[dict] = None,
) -> None:
    """Stops the instance where it is; nobody is asked anything more. No commit."""
    instance.status = "failed"
    instance.error = code
    instance.error_node_id = instance.current_node_id
    instance.finished_at = _now()  # wake_at stays: a wait that is retried goes on for the same time
    tasks_repository.cancel_unfinished(db, instance.id, instance.organisation_id)
    # from the stored document, which may be what can't be read
    nodes = instance.version.document.get("nodes", [])
    node_type = next((n.get("type") for n in nodes if n.get("id") == instance.current_node_id), None)
    record(
        db, instance, "workflow.instance_failed", step=instance.step_number + 1, node=instance.current_node_id,
        node_type=node_type, error=code, kind=kind, attempts=instance.attempts,
        **(data or {}),
    )
    announce(db, instance)
    if code != "response_anonymised":  # retention's doing, and there is nothing to put right
        _alert(db, instance)


def _run_node(db: Session, instance: WorkflowInstance) -> None:
    """Runs the node the instance stands at and moves it on. No commit."""
    document = WorkflowDocument.model_validate(instance.version.document)
    node = next((n for n in document.nodes if n.id == instance.current_node_id), None)
    if node is None:
        raise StepFailed("node_missing")
    run = EXECUTORS.get(node.type)
    if run is None:
        raise StepFailed("node_not_supported")
    result = run(Step(db, instance, node))

    port = outcome = None
    instance.attempts = 0
    instance.available_at = _now()
    if isinstance(result, Go):
        port = result.port
        edge, instance.passes = take(document, node.id, port, instance.passes)
        instance.current_node_id = edge.target
    elif isinstance(result, Wait):
        instance.status = "waiting"
    elif isinstance(result, Restart):
        trigger = next(n for n in document.nodes if n.type == "trigger")
        edge, instance.passes = take(document, trigger.id, "next", {})
        instance.current_node_id, instance.fields = edge.target, result.fields
        instance.decisions, instance.route = {}, []
        table_repository.let_go(db, instance.id, instance.organisation_id)
    else:
        outcome = result.outcome
        instance.status, instance.outcome, instance.finished_at = "completed", outcome, _now()
    instance.step_number += 1
    record(
        db, instance, "workflow.step", step=instance.step_number, node=node.id, node_type=node.type, port=port,
        outcome=outcome, **result.data,
    )
    if node.type in ASKS_PEOPLE or instance.status != "running":
        announce(db, instance)
    if instance.status == "completed":
        record(db, instance, "workflow.instance_finished", outcome=outcome, steps=instance.step_number)
        if instance.parent_id is not None:
            sub_workflows.finished(db, instance)


def undo(db: Session) -> None:
    """Rolls back. If the server has closed the connection it did so itself,
    and the session goes on with another one."""
    try:
        db.rollback()
    except SQLAlchemyError:
        db.invalidate()


def _advance(db: Session, instance_id: int, organisation_id: int) -> str:
    """One step of one instance: its status afterwards, "retrying", or
    "skipped" when it is another worker's, not due or gone."""
    repository.limit_waits(db)
    instance = repository.lock_due_instance(db, instance_id, organisation_id, now=_now())
    if instance is None:
        db.rollback()
        return SKIPPED
    if instance.attempts >= Env.WORKFLOWS_MAX_ATTEMPTS:
        # the last attempt never came back
        stop(db, instance, "worker_stopped")
        db.commit()
        return "failed"
    instance.status = "running"  # it may have waited for a time that has come
    instance.attempts += 1
    instance.available_at = _now() + timedelta(seconds=Env.WORKFLOWS_LEASE_SECONDS)
    claim = {"step_number": instance.step_number, "attempt": instance.attempts}
    submission_id = instance.submission_id
    db.commit()

    try:
        repository.limit_waits(db)
        # The response first, then its instance, as deleting or anonymising a
        # response takes them: the other way round, the two could each wait for
        # the other. It also keeps the response as the step read it.
        if submission_id is not None:
            submissions_repository.lock_submission(db, submission_id)
        instance = repository.lock_claimed_instance(db, instance_id, organisation_id, **claim)
        if instance is None:
            db.rollback()
            return SKIPPED
        _run_node(db, instance)
        status = instance.status
        db.commit()
        return status
    except Exception as exc:
        undo(db)
        return _after_error(db, instance_id, organisation_id, claim, exc)


def _after_error(db: Session, instance_id: int, organisation_id: int, claim: dict[str, int], exc: Exception) -> str:
    """Notes a step that raised, in a transaction of its own: what the step
    did is already undone."""
    repository.limit_waits(db)
    instance = repository.lock_claimed_instance(db, instance_id, organisation_id, **claim)
    if instance is None:
        # gone with its response, or the step was saved after all and only the
        # answer to its commit was lost
        db.rollback()
        return SKIPPED
    kind = type(exc).__name__
    if isinstance(exc, StepFailed):
        stop(db, instance, exc.code, data=exc.data)
    elif instance.attempts >= Env.WORKFLOWS_MAX_ATTEMPTS:
        stop(db, instance, "step_error", kind=kind)
    else:
        instance.available_at = _now() + _backoff(instance.attempts)
    reason = exc.code if isinstance(exc, StepFailed) else kind
    logger.warning(
        "workflow instance {}: step {} at node {} failed ({}), attempt {}",
        instance_id, instance.step_number + 1, instance.current_node_id, reason, instance.attempts,
    )
    status = instance.status
    db.commit()
    return RETRYING if status == "running" else status


# --- the job ---------------------------------------------------------------------


def due(db: Session) -> list[tuple[int, int]]:
    """The instances whose next step is due, as (id, organisation id). `db` is
    the job's system session, used for nothing else."""
    return repository.due_instances(db, now=_now(), limit=Env.WORKFLOWS_RUN_BATCH_SIZE)


def run(instances: list[tuple[int, int]]) -> dict[str, int]:
    """Moves these instances on until each waits, ends or fails, or the time
    is up. They take turns of a few steps, so one that goes round a loop
    doesn't keep the others waiting. What is left is due in the next run."""
    started = time.monotonic()
    counts = {"steps": 0, "completed": 0, "waiting": 0, "failed": 0, RETRYING: 0, SKIPPED: 0, BROKEN: 0}
    waiting_turn = deque(instances)

    def out_of_time() -> bool:
        return time.monotonic() - started > Env.WORKFLOWS_RUN_MAX_SECONDS

    while waiting_turn and not out_of_time():
        instance_id, organisation_id = waiting_turn.popleft()
        status = "running"
        try:
            # one session each: an ordinary one can't move to another organisation
            with database.organisation_session(organisation_id) as db:
                for _ in range(Env.WORKFLOWS_STEPS_PER_TURN):
                    status = _advance(db, instance_id, organisation_id)
                    if status in ("running", "waiting", "completed"):
                        counts["steps"] += 1
                    if status != "running" or out_of_time():
                        break
        except Exception as exc:
            # not even the failure could be saved. It stays due, or is again
            # once its lease is over; raising would run the whole job again
            logger.error("workflow instance {} couldn't be saved: {}", instance_id, type(exc).__name__)
            status = BROKEN
        if status == "running":
            waiting_turn.append((instance_id, organisation_id))
        else:
            counts[status] += 1
    return counts
