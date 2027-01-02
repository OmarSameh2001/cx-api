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
from modules.audit import access as audit_access
from modules.audit.model import AuditEvent
from modules.auth.dto import EmployeePrincipal
from modules.data_tables import repository as data_tables_repository
from modules.data_tables import service as data_tables_service
from modules.forms import behaviour
from modules.submissions import repository as submissions_repository
from modules.submissions import service as submissions_service
from modules.submissions.model import Submission
from modules.workflow_tasks import repository as tasks_repository
from modules.workflows import approvals, context, engine
from modules.workflows import repository as workflows_repository
from modules.workflows.model import WorkflowInstance, WorkflowVersion
from modules.workflows.steps import announce, record, wake

from . import repository
from .dto import (
    ChildInstance, InstancePath, InstanceRead, InstanceStep, InstanceSummary, PathDocument, PathEdge, PathNode, StuckInstance,
    VisitedStep,
)

READ, CHANGE = "workflows:read", "workflows:publish"
# why a run stopped, when the same step can only stop for it again
FINAL_ERRORS = frozenset({"port_unconnected", "node_missing", "return_in_sub", "too_deep", "too_many_started"})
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
    limit: int, offset: int, only_ids: Optional[list[int]] = None,
) -> Page[InstanceSummary]:
    """`only_ids`: of these at most, by the same rules (what is behind a chart)."""
    rows, total = repository.list_runs(
        db, employee.organisation_id, status=status, workflow_id=workflow_id,
        kept=submissions_service.kept_from_subject(employee), limit=limit, offset=offset, only_ids=only_ids,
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


def _tables_behind(
    db: Session, conditions: list[dict[str, Any]], nodes: dict[str, dict[str, Any]], organisation_id: int
) -> set[Optional[int]]:
    """The data tables whose rows these condition nodes went by. None among
    them: one that can't be told any more."""
    paths = [
        path for node in conditions for branch in (node.get("config") or {}).get("branches") or []
        for path in context.paths(branch.get("when"))
    ]
    refs = [context.parse_ref(path) if path is not None else None for path in paths]
    behind: set[Optional[int]] = {None} if None in paths else set()
    linked = []
    for ref in refs:
        if ref is None or ref.root != "rows":
            continue
        run = (nodes.get(ref.name, {}).get("config") or {}).get("run") or {}
        behind.add(run.get("table_id"))
        if ref.linked is not None:
            linked.append((run.get("table_id"), ref.key))
    if linked:
        found = data_tables_repository.get_tables(db, sorted({i for i, _ in linked if i is not None}), organisation_id)
        for table_id, key in linked:
            columns = found[table_id].definition["columns"] if table_id in found else []
            behind.add(next((c.get("table_id") for c in columns if c["key"] == key), None))
    return behind


def _since_restart(entries: list[AuditEvent]) -> list[AuditEvent]:
    """One entry for each time it came to a node: a step that waited has others
    before the one it left by."""
    last = max((i for i, e in enumerate(entries) if (e.data or {}).get("resubmitted")), default=-1)
    left: list[AuditEvent] = []
    for entry in entries[last + 1:]:
        before = left[-1].data if left else None
        if before is not None and before.get("port") is None and before.get("node") == entry.data.get("node"):
            left.pop()
        left.append(entry)
    return left


def get_path(db: Session, instance_id: int, employee: EmployeePrincipal) -> InstancePath:
    """Nothing of the way where the step is blank (_summary), on any anonymous
    response (audit.access: every turn narrows down who sent it), or when a
    condition went by a data table the caller can't read, as the next step says
    which way, or by another response's answers or one they may not review."""
    instance, submission = _get(db, instance_id, employee)
    organisation_id = employee.organisation_id
    run = repository.get_run(db, instance.id, organisation_id)
    document = instance.version.document
    nodes = {n["id"]: n for n in document.get("nodes", [])}
    hidden = context.hides_sender(**_about(run)) or (submission is not None and context.is_anonymous(submission))
    entries = [] if hidden else _since_restart(repository.steps_taken(db, instance.id, organisation_id))
    if not hidden:
        passed = {e.data["node"] for e in entries if audit_access.passed_condition(e)}
        tables = _tables_behind(db, [nodes[i] for i in sorted(passed) if i in nodes], nodes, organisation_id)
        hidden = bool(tables) and (
            None in tables or not tables <= data_tables_service.readable_ids(db, tables, employee)
        )
    if not hidden:
        # the next step says which way a condition went, so leaving out its port
        # isn't enough. Data tables were looked at above
        hidden = any(
            i not in nodes or context.reads_other_answers(nodes[i], child=instance.parent_id is not None, tables=False)
            for i in passed
        ) or not audit_access.unreviewed_rows(db, entries, employee).isdisjoint(
            e.id for e in entries if audit_access.passed_condition(e)
        )
    return InstancePath(
        id=instance.id, workflow_id=instance.workflow_id, workflow_name=run.workflow_name,
        version=instance.version.number, status=instance.status,
        document=PathDocument(
            nodes=[
                PathNode(id=n["id"], type=n["type"], name=n.get("name") or "", position=n.get("position") or {"x": 0, "y": 0})
                for n in nodes.values()
            ],
            edges=[
                PathEdge(id=e["id"], source=e["source"], port=e.get("port") or "next", target=e["target"])
                for e in document.get("edges", [])
            ],
        ),
        visited=[] if hidden else [
            VisitedStep(
                n=n, node_id=e.data["node"], at=e.occurred_at,
                port=e.data.get("port"),
            )
            for n, e in enumerate(entries, start=1)
        ],
        current_node_id=instance.current_node_id if not hidden and instance.status in ("running", "waiting", "failed") else None,
        error_node_id=None if hidden else instance.error_node_id, hidden=hidden,
    )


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
        announce(db, one)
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
    announce(db, instance)
    return _saved(db, instance, submission, employee, locale)
