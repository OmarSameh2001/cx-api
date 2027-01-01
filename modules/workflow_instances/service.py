"""The runs of workflows (T4.1.2): where each stands, which need somebody, and
stopping one or starting it again.

workflows:read shows the runs of the organisation, without who is asked and
without anything of the answers; workflows:publish, which decides what runs,
may cancel and retry. One about a response that the caller must not know of is
a 404, like one of another organisation.

Every change holds the response and then the instances, the engine's own
order, so it takes turns with a step, a decision and a deadline.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import Row
from sqlalchemy.orm import Session

from common import i18n
from common.dto import Page
from common.errors import AppError
from modules.auth.dto import EmployeePrincipal
from modules.data_tables import service as data_tables_service
from modules.forms import behaviour
from modules.submissions import repository as submissions_repository
from modules.submissions import service as submissions_service
from modules.submissions.model import Submission
from modules.workflow_tasks import repository as tasks_repository
from modules.workflows import approvals, context, engine
from modules.workflows import repository as workflows_repository
from modules.workflows.model import WorkflowInstance, WorkflowVersion
from modules.workflows.steps import record, wake

from . import repository
from .dto import ChildInstance, InstanceRead, InstanceStep, InstanceSummary, StuckInstance

READ, CHANGE = "workflows:read", "workflows:publish"
# why a run stopped, when the same step can only stop for it again
FINAL_ERRORS = frozenset({"port_unconnected", "node_missing", "return_in_sub", "too_deep"})
# a step that should have been taken this long ago isn't just waiting its turn
LATE_AFTER = timedelta(minutes=15)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- reading ---------------------------------------------------------------------


def _node(version: Optional[WorkflowVersion], node_id: str) -> dict[str, Any]:
    nodes = version.document.get("nodes", []) if version is not None else []
    return next((n for n in nodes if n.get("id") == node_id), {})


def _about(run: Row) -> dict[str, Any]:
    """What context.hides_sender goes by."""
    return {
        "anonymous": run.type is None or behaviour.is_anonymous(run),
        "requester_id": run.WorkflowInstance.requester_id,
    }


def _wakes_at(instance: WorkflowInstance, node: dict[str, Any]) -> Optional[datetime]:
    """When its wait is over, unless that is a date worked out from the answers."""
    if instance.status not in ("running", "waiting") or node.get("type") != "wait":
        return None
    config = node.get("config") or {}
    return instance.wake_at if config.get("duration") or not context.paths(config.get("until")) else None


def _table_of(instance: WorkflowInstance, version: Optional[WorkflowVersion]) -> Optional[int]:
    """The data table of the step it stopped at, when that stopped for its rows."""
    if instance.error not in context.ABOUT_ROWS:
        return None
    config = _node(version, instance.error_node_id or "").get("config") or {}
    return (config.get("run") or {}).get("table_id")


def _read_tables(
    db: Session, runs: list[tuple[WorkflowInstance, Optional[WorkflowVersion]]], employee: EmployeePrincipal
) -> set[int]:
    """Those of these tables that the caller may read: none is asked for
    unless a run stopped for its rows."""
    return data_tables_service.readable_ids(db, {_table_of(*run) for run in runs} - {None}, employee)


def _summary(run: Row, version: Optional[WorkflowVersion], locale: str, tables: set[int]) -> dict[str, Any]:
    instance: WorkflowInstance = run.WorkflowInstance
    node, node_id = _node(version, instance.current_node_id), instance.current_node_id
    started_at, updated_at, finished_at = instance.started_at, instance.updated_at, instance.finished_at
    error = context.told_error(
        instance.error, **_about(run), reads_table=_table_of(instance, version) in tables
    ) if instance.error is not None else None
    if context.hides_sender(**_about(run)):
        # A form somebody filled in for it has the same time: only the day.
        # Another workflow started it at such a time too
        node, node_id = {}, ""
        updated_at, finished_at = context.by_day(updated_at), context.by_day(finished_at)
        started_at = context.by_day(started_at) if instance.parent_id is not None else started_at
    return {
        "id": instance.id, "workflow_id": instance.workflow_id, "workflow_name": run.workflow_name,
        "version": version.number if version is not None else 0, "status": instance.status,
        "outcome": instance.outcome, "form_name": run.form_name, "submission_id": instance.submission_id,
        "step": InstanceStep(node_id=node_id, title=node.get("name") or "", type=node.get("type")),
        "error": error, "error_message": i18n.t(f"workflow_errors.{error}", locale) if error is not None else None,
        "parent_id": instance.parent_id, "started_at": started_at, "updated_at": updated_at,
        "finished_at": finished_at, "wake_at": _wakes_at(instance, node),
    }


def _with_versions(rows: list[Row], versions: dict[int, WorkflowVersion]) -> list[tuple]:
    return [(r.WorkflowInstance, versions.get(r.WorkflowInstance.version_id)) for r in rows]


def list_instances(
    db: Session, employee: EmployeePrincipal, locale: str, *, status: Optional[str], workflow_id: Optional[int],
    limit: int, offset: int,
) -> Page[InstanceSummary]:
    rows, total = repository.list_runs(
        db, employee.organisation_id, status=status, workflow_id=workflow_id,
        kept=submissions_service.kept_from_subject(employee), limit=limit, offset=offset,
    )
    versions = workflows_repository.versions(db, (r.WorkflowInstance.version_id for r in rows))
    tables = _read_tables(db, _with_versions(rows, versions), employee)
    items = [
        InstanceSummary(**_summary(r, versions.get(r.WorkflowInstance.version_id), locale, tables)) for r in rows
    ]
    return Page(items=items, total=total, limit=limit, offset=offset)


def list_stuck(
    db: Session, employee: EmployeePrincipal, locale: str, *, limit: int, offset: int
) -> Page[StuckInstance]:
    rows, total = repository.list_stuck(
        db, employee.organisation_id, late_before=_now() - LATE_AFTER,
        kept=submissions_service.kept_from_subject(employee), limit=limit, offset=offset,
    )
    versions = workflows_repository.versions(db, (r.WorkflowInstance.version_id for r in rows))
    tables = _read_tables(db, _with_versions(rows, versions), employee)
    items = [
        StuckInstance(**_summary(r, versions.get(r.WorkflowInstance.version_id), locale, tables), reason=r.reason)
        for r in rows
    ]
    return Page(items=items, total=total, limit=limit, offset=offset)


def _get(db: Session, instance_id: int, employee: EmployeePrincipal) -> tuple[WorkflowInstance, Optional[Submission]]:
    instance = workflows_repository.get_instance(db, instance_id, employee.organisation_id)
    if instance is None:
        raise AppError(404, "workflows.instance_not_found")
    submission = None
    if instance.submission_id is not None:
        submission = submissions_repository.get_submission(db, instance.submission_id)
    if submission is not None and submissions_service.is_kept_from_subject(db, submission, employee):
        raise AppError(404, "workflows.instance_not_found")
    return instance, submission


def _is_anonymised(submission: Optional[Submission]) -> bool:
    return submission is not None and submission.anonymised_at is not None


def _read(
    db: Session, instance: WorkflowInstance, submission: Optional[Submission], employee: EmployeePrincipal, locale: str
) -> InstanceRead:
    organisation_id, may_change = employee.organisation_id, {READ, CHANGE} <= set(employee.permissions)
    run = repository.get_run(db, instance.id, organisation_id)
    hidden = context.hides_sender(**_about(run))
    return InstanceRead(
        **_summary(run, instance.version, locale, _read_tables(db, [(instance, instance.version)], employee)), steps_done=0 if hidden else instance.step_number,
        attempts=instance.attempts,
        open_tasks=0 if hidden else repository.open_tasks(db, instance.id, organisation_id),
        children=[] if hidden else [
            ChildInstance(id=c.id, workflow_name=c.workflow_name, status=c.status, outcome=c.outcome)
            for c in repository.children(db, instance.id, organisation_id)
        ],
        can_cancel=may_change and instance.status in repository.UNFINISHED,
        can_retry=(
            may_change and instance.status == "failed" and instance.error not in FINAL_ERRORS
            and not _is_anonymised(submission)
        ),
    )


def get_instance(db: Session, instance_id: int, employee: EmployeePrincipal, locale: str) -> InstanceRead:
    instance, submission = _get(db, instance_id, employee)
    return _read(db, instance, submission, employee, locale)


# --- changing --------------------------------------------------------------------


def _locked(
    db: Session, instance_id: int, employee: EmployeePrincipal
) -> tuple[WorkflowInstance, Optional[Submission]]:
    """The instance, held with its response until the commit."""
    seen, _ = _get(db, instance_id, employee)
    if seen.submission_id is not None:
        submissions_repository.lock_submission(db, seen.submission_id)
        db.expire_all()  # retention may have been at the response while this waited for it
    if workflows_repository.lock_instance(db, instance_id, employee.organisation_id) is None:
        raise AppError(404, "workflows.instance_not_found")
    return _get(db, instance_id, employee)


def _saved(
    db: Session, instance: WorkflowInstance, submission: Optional[Submission], employee: EmployeePrincipal, locale: str
) -> InstanceRead:
    db.flush()
    db.refresh(instance)
    read = _read(db, instance, submission, employee, locale)
    db.commit()
    return read


def cancel(db: Session, instance_id: int, employee: EmployeePrincipal, locale: str) -> InstanceRead:
    """Stops a run for good, with every run it started. A run that waited for
    this one can't go on either, and stops as failed: retried, it starts
    another."""
    instance, submission = _locked(db, instance_id, employee)
    if instance.status == "cancelled":
        return _read(db, instance, submission, employee, locale)
    if instance.status not in repository.UNFINISHED:
        raise AppError(409, "workflow_instances.not_cancellable")
    for one in (instance, *repository.lock_unfinished_below(db, instance.id, instance.organisation_id)):
        one.status, one.finished_at, one.wake_at = "cancelled", _now(), None
        tasks_repository.cancel_unfinished(db, one.id, one.organisation_id)
        record(
            db, one, "workflow.instance_cancelled", source="api", actor_id=employee.id, node=one.current_node_id,
        )
    db.flush()
    if instance.parent_id is not None:
        parent = workflows_repository.lock_instance(db, instance.parent_id, instance.organisation_id)
        if parent is not None and parent.status == "waiting" and parent.step_number == instance.parent_step:
            engine.stop(db, parent, "sub_workflow_cancelled")
    return _saved(db, instance, submission, employee, locale)


def _is_round_settled(db: Session, instance: WorkflowInstance) -> bool:
    """What people decided came to something before it stopped."""
    tasks = tasks_repository.round_tasks(db, instance.id, instance.organisation_id, instance.round)
    if not tasks:
        return False
    config = _node(instance.version, tasks[0].node_id).get("config") or {}
    mode = config.get("mode") or "any" if tasks[0].kind == "approval" else "any"
    return approvals.settle(mode, [t.outcome for t in tasks]) is not None


def retry(db: Session, instance_id: int, employee: EmployeePrincipal, locale: str) -> InstanceRead:
    """Has the engine take the step it stopped at again. People who were still
    being asked when it stopped are asked anew."""
    instance, submission = _locked(db, instance_id, employee)
    if instance.status != "failed":
        raise AppError(409, "workflow_instances.not_failed")
    if _is_anonymised(submission):
        raise AppError(409, "workflow_instances.anonymised")
    before = instance.error
    if before in FINAL_ERRORS:
        raise AppError(409, "workflow_instances.cannot_retry")
    if before == "max_passes":
        instance.passes = {}  # else the loop would be refused again
    if instance.round is not None and not _is_round_settled(db, instance):
        instance.round = None
    instance.error = instance.error_node_id = instance.finished_at = None
    wake(instance, _now())
    record(
        db, instance, "workflow.instance_retried", source="api", actor_id=employee.id, node=instance.current_node_id,
        error=before,
    )
    return _saved(db, instance, submission, employee, locale)
