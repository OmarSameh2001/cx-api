"""What people do in a running workflow (E3.5): their inbox, taking a task,
deciding, sending a returned response again, and giving a task to someone else.

No permission is needed for one's own tasks: being asked is what gives access,
to that task and to the response it is about. A task of someone else, like one
of another organisation, is a 404. workflows:read shows every task of the
organisation without the answers and comments, and workflows:publish, which
decides what runs, may reassign one.

Every change holds the response and then the instance, the engine's own order,
so a decision, a step and a reassignment take turns.
"""

from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from sqlalchemy.orm import Session

from common.dto import Page
from common.errors import AppError
from modules.auth.dto import EmployeePrincipal
from modules.employees import repository as employees_repository
from modules.forms import behaviour, logic
from modules.forms.dto import DISPLAY_TYPES, respondent_config
from modules.forms.service import as_answered
from modules.roles import repository as roles_repository
from modules.submissions import repository as submissions_repository
from modules.submissions import service as submissions_service
from modules.submissions.model import Submission
from modules.units import repository as units_repository
from modules.workflows import approvals, context
from modules.workflows import repository as workflows_repository
from modules.workflows.model import WorkflowInstance
from modules.workflows.steps import record

from . import repository
from .dto import (
    HistoryEntry, PassedCondition, Reassignment, Ref, RequestAnswer, TaskDecision, TaskRead, TaskReassign, TaskRequest,
    TaskResubmit, TaskSummary, TaskWhy,
)
from .model import WorkflowTask

READ_ALL, REASSIGN = "workflows:read", "workflows:publish"
_OUTCOMES = {"approval": ("approved", "rejected"), "task": ("done",), "revision": ()}


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- whose it is -----------------------------------------------------------------


def _in_pool(task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal) -> bool:
    """It is for the caller's role in their unit, taken or not, and isn't
    about their own request."""
    if task.role_id is None or task.unit_id is None:
        return False
    if (task.role_id, task.unit_id) != (employee.role_id, employee.unit_id):
        return False
    return task.kind != "approval" or instance.requester_id != employee.id


def _is_theirs(task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal) -> bool:
    """The caller is asked to do it, or did it."""
    if task.decided_by == employee.id:
        return True
    if task.opened_at is None:
        return False  # their turn hasn't come, or never did
    if task.assignee_id is not None:
        return task.assignee_id == employee.id
    return task.status == "open" and _in_pool(task, instance, employee)


def _get(db: Session, task_id: int, employee: EmployeePrincipal) -> tuple[WorkflowTask, WorkflowInstance]:
    task = repository.get_task(db, task_id, employee.organisation_id)
    instance = workflows_repository.get_instance(db, task.instance_id, employee.organisation_id) if task else None
    if task is None or instance is None:
        raise AppError(404, "workflow_tasks.not_found")
    return task, instance


def _readable(
    db: Session, task_id: int, employee: EmployeePrincipal
) -> tuple[WorkflowTask, WorkflowInstance, bool]:
    """The task, and whether the caller may read what was answered and written."""
    task, instance = _get(db, task_id, employee)
    theirs = _is_theirs(task, instance, employee)
    if not theirs and READ_ALL not in employee.permissions:
        raise AppError(404, "workflow_tasks.not_found")
    return task, instance, theirs


def _locked(
    db: Session, task_id: int, employee: EmployeePrincipal
) -> tuple[WorkflowTask, WorkflowInstance, list[WorkflowTask]]:
    """The task, its instance and its whole round, held until the commit."""
    seen, instance = _get(db, task_id, employee)
    instance_id, round_ = seen.instance_id, seen.round
    if instance.submission_id is not None:
        submissions_repository.lock_submission(db, instance.submission_id)
    instance = workflows_repository.lock_instance(db, instance_id, employee.organisation_id)
    tasks = repository.round_tasks(db, instance_id, employee.organisation_id, round_) if instance else []
    task = next((t for t in tasks if t.id == task_id), None)
    if task is None:
        raise AppError(404, "workflow_tasks.not_found")
    return task, instance, tasks


def _submission(db: Session, instance: WorkflowInstance) -> Optional[Submission]:
    if instance.submission_id is None:
        return None
    found = submissions_repository.get_submission(db, instance.submission_id)
    if found is None or found.form is None or found.form.organisation_id != instance.organisation_id:
        return None
    return found


def _is_anonymous(submission: Optional[Submission]) -> bool:
    """Who sent it isn't told, also when the form became anonymous since."""
    return submission is None or context.is_anonymous(submission)


def _is_open(task: WorkflowTask, instance: WorkflowInstance) -> bool:
    return task.status == "open" and instance.status == "waiting" and instance.round == task.round


# --- reading ---------------------------------------------------------------------


def _node(instance: WorkflowInstance, node_id: str) -> dict[str, Any]:
    nodes = instance.version.document.get("nodes", [])
    return next((n for n in nodes if n.get("id") == node_id), {})


def _names(db: Session, ids: Iterable[Optional[int]], organisation_id: int) -> dict[int, str]:
    wanted = sorted({i for i in ids if i is not None})
    people = employees_repository.get_employees_in_organisation(db, wanted, organisation_id) if wanted else []
    return {p.id: f"{p.first_name} {p.last_name}".strip() for p in people}


def _ref(names: dict[int, str], employee_id: Optional[int]) -> Optional[Ref]:
    return Ref(id=employee_id, name=names.get(employee_id)) if employee_id is not None else None


def _summary(
    task: WorkflowTask, instance: WorkflowInstance, names: dict[int, str], *, workflow_name: str,
    form_name: Optional[str], anonymous: bool,
) -> dict[str, Any]:
    return {
        "id": task.id, "kind": task.kind, "status": task.status, "title": task.title, "instance_id": instance.id,
        "workflow_name": workflow_name, "form_name": form_name, "submission_id": instance.submission_id,
        "requester": None if anonymous else _ref(names, instance.requester_id),
        # a returned response is its sender's
        "assignee": None if anonymous and task.kind == "revision" else _ref(names, task.assignee_id),
        "opened_at": task.opened_at, "outcome": task.outcome,
        "decided_at": task.decided_at,
    }


def list_tasks(
    db: Session, employee: EmployeePrincipal, *, everyone: bool, done: bool, limit: int, offset: int
) -> Page[TaskSummary]:
    if everyone and READ_ALL not in employee.permissions:
        raise AppError(403, "auth.permissions_missing", missing=READ_ALL)
    rows, total = repository.list_tasks(db, employee, everyone=everyone, done=done, limit=limit, offset=offset)
    names = _names(
        db, (i for r in rows for i in (r.WorkflowTask.assignee_id, r.WorkflowInstance.requester_id)),
        employee.organisation_id,
    )
    items = [
        TaskSummary(**_summary(
            r.WorkflowTask, r.WorkflowInstance, names, workflow_name=r.workflow_name, form_name=r.form_name,
            anonymous=r.type is None or behaviour.is_anonymous(r),
        ))
        for r in rows
    ]
    return Page(items=items, total=total, limit=limit, offset=offset)


def _request(submission: Submission) -> TaskRequest:
    """What was answered, without the right answers or the marks. Questions
    the respondent wasn't shown are left out."""
    form = as_answered(submission)
    answers = submission.answers or {}
    path = submissions_service.path_of(
        form, answers, submission.hidden_fields, submissions_service.respondent_of(submission)
    )
    skipped = logic.not_shown_ids(form, path)
    return TaskRequest(
        submission_id=submission.id, submitted_at=submission.submitted_at, edited_at=submission.edited_at,
        answers=[
            RequestAnswer(
                field_id=f.id, key=f.key, question=f.question, type=f.type, options=f.options,
                config=respondent_config(f.type, f.config), answer=answers.get(str(f.id)),
            )
            for f in logic.ordered_fields(form) if f.type not in DISPLAY_TYPES and str(f.id) not in skipped
        ],
    )


def _conditions(instance: WorkflowInstance, route: list[dict[str, str]]) -> list[PassedCondition]:
    passed = []
    for step in route:
        node = _node(instance, step["node"])
        branches = (node.get("config") or {}).get("branches") or []
        branch = next((b for b in branches if b.get("id") == step["port"]), None)
        passed.append(PassedCondition(
            node_id=step["node"], title=node.get("name") or "",
            branch=(branch.get("label") or branch["id"]) if branch else None,
            when=branch.get("when") if branch else None,
        ))
    return passed


def _why(db: Session, task: WorkflowTask, instance: WorkflowInstance, *, anonymous: bool) -> TaskWhy:
    trace, organisation_id = task.trace or {}, instance.organisation_id
    if anonymous and trace.get("of") == "requester":
        # their managers and their unit would say who sent it
        trace = {k: v for k, v in trace.items() if k not in ("path", "unit_id")}
    moves = trace.get("reassigned") or []
    path = trace.get("path") or []
    names = _names(db, [*path, *(m[k] for m in moves for k in ("from", "to", "by"))], organisation_id)
    role = unit = None
    if trace.get("role_id") is not None:
        found = roles_repository.get_role(db, trace["role_id"], organisation_id)
        role = Ref(id=trace["role_id"], name=found.name if found is not None else None)
    if trace.get("unit_id") is not None:
        found = units_repository.get_unit(db, trace["unit_id"])
        known = found is not None and found.organisation_id == organisation_id
        unit = Ref(id=trace["unit_id"], name=found.name if known else None)
    return TaskWhy(
        rule=trace.get("kind"), of=trace.get("of"), levels=trace.get("levels"), path=[_ref(names, i) for i in path],
        role=role, unit=unit,
        # the rules a request is judged by aren't shown to who sent it
        conditions=[] if task.kind == "revision" else _conditions(instance, trace.get("route") or []),
        reassigned=[
            Reassignment(
                from_employee=_ref(names, m["from"]), to_employee=_ref(names, m["to"]), by=_ref(names, m["by"]),
                at=m["at"],
            )
            for m in moves
        ],
    )


def _read(
    db: Session, task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal, *, theirs: bool
) -> TaskRead:
    submission = _submission(db, instance)
    config = _node(instance, task.node_id).get("config") or {}
    names = _names(db, [task.assignee_id, instance.requester_id], employee.organisation_id)
    anonymous = _is_anonymous(submission)
    # on an anonymous response only its sender's own token tells
    own = task.kind == "approval" and submission is not None and submissions_service.is_owner(submission, employee)
    is_open = _is_open(task, instance) and not own
    return TaskRead(
        **_summary(
            task, instance, names,
            workflow_name=repository.workflow_name(db, instance.workflow_id, employee.organisation_id),
            form_name=submission.form.name if submission is not None else None,
            anonymous=anonymous,
        ),
        instructions=config.get("instructions") or "",
        mode=config.get("mode") if task.kind == "approval" else None,
        comment_required_on_reject=bool(config.get("comment_required_on_reject")),
        can_claim=is_open and theirs and task.assignee_id is None,
        can_decide=is_open and theirs and task.kind != "revision",
        can_resubmit=is_open and theirs and task.kind == "revision",
        can_reassign=_may_reassign(task, instance) and REASSIGN in employee.permissions,
        comment=task.comment if theirs else None, why=_why(db, task, instance, anonymous=anonymous),
        request=_request(submission) if theirs and submission is not None else None,
    )


def get_task(db: Session, task_id: int, employee: EmployeePrincipal) -> TaskRead:
    task, instance, theirs = _readable(db, task_id, employee)
    return _read(db, task, instance, employee, theirs=theirs)


def get_history(db: Session, task_id: int, employee: EmployeePrincipal) -> list[HistoryEntry]:
    """Everything the workflow asked anyone, oldest first. Comments are for
    those it asks; who sent the response reads only why it was rejected."""
    task, instance, theirs = _readable(db, task_id, employee)
    tasks = repository.instance_tasks(db, instance.id, employee.organisation_id)
    names = _names(db, (i for t in tasks for i in (t.assignee_id, t.decided_by)), employee.organisation_id)

    anonymous = _is_anonymous(_submission(db, instance))

    def person(entry: WorkflowTask, employee_id: Optional[int]) -> Optional[Ref]:
        return None if anonymous and entry.kind == "revision" else _ref(names, employee_id)

    def shown(entry: WorkflowTask) -> bool:
        return theirs and (task.kind != "revision" or entry.outcome == "rejected")

    return [
        HistoryEntry(
            task_id=t.id, kind=t.kind, status=t.status, title=t.title, round=t.round,
            assignee=person(t, t.assignee_id), decided_by=person(t, t.decided_by), outcome=t.outcome,
            comment=t.comment if shown(t) else None, opened_at=t.opened_at, decided_at=t.decided_at,
        )
        for t in tasks
    ]


# --- doing -----------------------------------------------------------------------


def _ensure_theirs(task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal) -> None:
    if _is_theirs(task, instance, employee):
        return
    if task.status == "open" and _in_pool(task, instance, employee):
        raise AppError(409, "workflow_tasks.already_claimed")
    raise AppError(404, "workflow_tasks.not_found")


def _ensure_open(task: WorkflowTask, instance: WorkflowInstance) -> None:
    if not _is_open(task, instance):
        raise AppError(409, "workflow_tasks.closed")


def _ensure_not_own(db: Session, task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal) -> None:
    """Nobody approves what they sent. Asked again here because on an
    anonymous response only the sender's own token shows it was them."""
    if task.kind != "approval" or instance.submission_id is None:
        return
    submission = _submission(db, instance)
    if submission is None:
        raise AppError(404, "workflow_tasks.not_found")
    if instance.requester_id == employee.id or submissions_service.is_owner(submission, employee):
        raise AppError(403, "workflow_tasks.own_request")


def _done_before(task: WorkflowTask, employee: EmployeePrincipal, key: str, outcome: str) -> bool:
    """This very decision was saved already: the request is a repeat."""
    if task.status != "done":
        return False
    if task.decided_by != employee.id or task.decision_key != key:
        raise AppError(409, "workflow_tasks.already_decided")
    if task.outcome != outcome:
        raise AppError(409, "workflow_tasks.key_reused")
    return True


def _wake(instance: WorkflowInstance) -> None:
    """The engine takes its next step from here."""
    instance.status, instance.attempts, instance.available_at = "running", 0, _now()


def _finish(task: WorkflowTask, employee: EmployeePrincipal, *, outcome: str, key: str, comment: Optional[str]) -> None:
    task.status, task.outcome, task.comment = "done", outcome, comment
    task.assignee_id = task.decided_by = employee.id
    task.decided_at, task.decision_key = _now(), key


def _saved(
    db: Session, task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal, *, theirs: bool = True
) -> TaskRead:
    db.flush()
    read = _read(db, task, instance, employee, theirs=theirs)
    db.commit()
    return read


def claim(db: Session, task_id: int, employee: EmployeePrincipal) -> TaskRead:
    """Takes a task that is for anyone with the caller's role in their unit.
    One that is already the caller's stays theirs."""
    task, instance, _ = _locked(db, task_id, employee)
    _ensure_theirs(task, instance, employee)
    _ensure_open(task, instance)
    if task.assignee_id is None:
        _ensure_not_own(db, task, instance, employee)
        task.assignee_id, task.claimed_at = employee.id, _now()
        record(db, instance, "workflow.task_claimed", source="api", actor_id=employee.id, task_id=task.id,
               node=task.node_id)
    return _saved(db, task, instance, employee)


def decide(db: Session, task_id: int, payload: TaskDecision, employee: EmployeePrincipal) -> TaskRead:
    """Approves, rejects or marks as done. Once that settles the step, those
    who haven't decided are no longer asked and the workflow goes on."""
    task, instance, tasks = _locked(db, task_id, employee)
    _ensure_theirs(task, instance, employee)
    if _done_before(task, employee, payload.decision_key, payload.outcome):
        return _saved(db, task, instance, employee)
    _ensure_open(task, instance)
    if payload.outcome not in _OUTCOMES[task.kind]:
        raise AppError(422, "workflow_tasks.wrong_outcome")
    _ensure_not_own(db, task, instance, employee)
    config = _node(instance, task.node_id).get("config") or {}
    if payload.outcome == "rejected" and config.get("comment_required_on_reject") and not payload.comment:
        raise AppError(422, "workflow_tasks.comment_required")

    submission = _submission(db, instance)
    # retention has been here and doesn't come back for what is written after it
    kept = submission is None or submission.anonymised_at is None
    _finish(
        task, employee, outcome=payload.outcome, key=payload.decision_key,
        comment=(payload.comment or None) if kept else None,
    )
    mode = config.get("mode", "any") if task.kind == "approval" else "any"
    settled = approvals.settle(mode, [t.outcome for t in tasks])
    if settled is not None:
        for other in tasks:
            if other.status in repository.UNFINISHED:
                other.status = "cancelled"
    if settled is not None or mode == "sequential":  # the engine asks the next one
        _wake(instance)
    record(
        db, instance, "workflow.task_decided", source="api", actor_id=employee.id, task_id=task.id,
        node=task.node_id, outcome=payload.outcome, settled=settled,
    )
    return _saved(db, task, instance, employee)


def _ensure_returned(db: Session, task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal) -> Submission:
    """The response a revision task is about, which the caller sent."""
    if task.kind != "revision":
        raise AppError(409, "workflow_tasks.not_returned")
    submission = _submission(db, instance)
    if submission is None or not submissions_service.is_owner(submission, employee):
        raise AppError(404, "workflow_tasks.not_found")
    return submission


def returned_submission_id(db: Session, task_id: int, employee: EmployeePrincipal) -> int:
    """The response the caller may change now, for its form."""
    task, instance = _get(db, task_id, employee)
    _ensure_theirs(task, instance, employee)
    submission = _ensure_returned(db, task, instance, employee)
    _ensure_open(task, instance)
    return submission.id


def resubmit(db: Session, task_id: int, payload: TaskResubmit, employee: EmployeePrincipal) -> TaskRead:
    """Saves the returned response's new answers, checked like any edit
    (T2.2.11), and starts the same instance over from its first step."""
    task, instance, _ = _locked(db, task_id, employee)
    _ensure_theirs(task, instance, employee)
    submission = _ensure_returned(db, task, instance, employee)
    if _done_before(task, employee, payload.decision_key, "resubmitted"):
        return _saved(db, task, instance, employee)
    _ensure_open(task, instance)
    submissions_service.apply_edit(db, submission, payload.answers, actor=employee, returned=True)
    _finish(task, employee, outcome="resubmitted", key=payload.decision_key, comment=None)
    _wake(instance)
    # as with submission.edited: the log mustn't name who sent an anonymous response
    actor = None if context.is_anonymous(submission) else employee.id
    record(db, instance, "workflow.task_resubmitted", source="api", actor_id=actor, task_id=task.id, node=task.node_id)
    return _saved(db, task, instance, employee)


def _may_reassign(task: WorkflowTask, instance: WorkflowInstance) -> bool:
    # a returned response is only its sender's to change
    return (
        task.kind != "revision" and task.status in repository.UNFINISHED
        and instance.status in ("waiting", "running") and instance.round == task.round
    )


def reassign(db: Session, task_id: int, payload: TaskReassign, employee: EmployeePrincipal) -> TaskRead:
    """Gives an unfinished task to an active employee of the organisation."""
    task, instance, tasks = _locked(db, task_id, employee)
    if not _may_reassign(task, instance):
        raise AppError(409, "workflow_tasks.not_reassignable")
    target, before = payload.employee_id, task.assignee_id
    if target != before:
        if not employees_repository.active_ids_in_organisation(db, [target], employee.organisation_id):
            raise AppError(422, "workflow_tasks.assignee_invalid")
        # not told on an anonymous response, where it would say who sent it:
        # they are refused when they decide
        if (
            task.kind == "approval" and target == instance.requester_id
            and not _is_anonymous(_submission(db, instance))
        ):
            raise AppError(422, "workflow_tasks.assignee_is_requester")
        # one vote each. Retention takes out who has voted (and the trace), so
        # then nobody can say whether it would be their second
        if any(t.status == "done" and not t.trace for t in tasks):
            raise AppError(409, "workflow_tasks.not_reassignable")
        if any(t is not task and t.assignee_id == target and t.status != "cancelled" for t in tasks):
            raise AppError(422, "workflow_tasks.already_asked")
        move = {"from": before, "to": target, "by": employee.id, "at": _now().isoformat()}
        task.trace = {**(task.trace or {}), "reassigned": [*((task.trace or {}).get("reassigned") or []), move]}
        # theirs alone: no longer anyone's with the role
        task.assignee_id, task.role_id, task.unit_id, task.claimed_at = target, None, None, None
        record(
            db, instance, "workflow.task_reassigned", source="api", actor_id=employee.id, task_id=task.id,
            node=task.node_id, from_employee=before, to_employee=target,
        )
    return _saved(db, task, instance, employee, theirs=_is_theirs(task, instance, employee))
