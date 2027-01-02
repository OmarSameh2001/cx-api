"""What people do in a running workflow (E3.5): their inbox, taking a task,
deciding, sending a returned response again, filling in another form (E4.1),
pausing its deadline (E4.2), and giving a task to someone else.

No permission is needed for one's own tasks: being asked is what gives access,
to that task and to the response it is about. Once the workflow has ended, who
did one keeps what they decided and wrote themselves, and no more (_reads).
Whoever sent the response reads only why it was rejected, and whoever it is
about isn't asked at all, nor told that there is a task. A task of someone
else, like one of another organisation, is a 404. workflows:read shows every
other task of the organisation without the answers and comments, and
workflows:publish, which decides what runs, may reassign one. Where a form is
anonymous now, no task tells anyone else who sent a response to it (_told).
One that a delegation gave to somebody (E4.2) is theirs alone until that is
over, and says whose it was (_hides_delegator: where that isn't told). From
then on it is nobody's until the job gives it back, and one they did is as
after the workflow's end (_is_over).

Every change holds the response and then the instance, the engine's own order,
so a decision, a step and a reassignment take turns.
"""

from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from sqlalchemy.orm import Session

from common.dto import Page
from common.errors import AppError
from common.services.business_time import add_working_time, working_time_between
from modules.auth.dto import EmployeePrincipal
from modules.employees import repository as employees_repository
from modules.forms import access as form_access
from modules.forms import behaviour, logic
from modules.forms import repository as forms_repository
from modules.forms.dto import DISPLAY_TYPES, read_config, respondent_config
from modules.forms.service import as_answered, lookup_labeller
from modules.results import service as results_service
from modules.roles import repository as roles_repository
from modules.shared.lookup import scope
from modules.submissions import repository as submissions_repository
from modules.submissions import service as submissions_service
from modules.submissions import subject as subjects
from modules.submissions.answer_rules import file_items
from modules.submissions.model import Submission
from modules.units import repository as units_repository
from modules.workflows import approvals, context, messages
from modules.workflows import repository as workflows_repository
from modules.workflows.model import WorkflowInstance, WorkflowVersion
from modules.workflows.steps import Step, announce, record, step_at, wake

from . import repository
from .dto import (
    AnswerStarted, FormStep, HistoryEntry, PassedCondition, Reassignment, Ref, RequestAnswer, TaskDecision, TaskRead,
    TaskReassign, TaskRequest, TaskResubmit, TaskSummary, TaskWhy,
)
from .model import WorkflowTask

READ_ALL, REASSIGN = "workflows:read", "workflows:publish"
_OUTCOMES = {"approval": ("approved", "rejected"), "task": ("done",), "revision": (), "form": ()}


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- whose it is -----------------------------------------------------------------


def _in_pool(db: Session, task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal) -> bool:
    """It is for the caller's role in their unit, taken or not, and isn't
    about their own request, nor about themselves."""
    if task.role_id is None or task.unit_id is None:
        return False
    if (task.role_id, task.unit_id) != (employee.role_id, employee.unit_id):
        return False
    if task.kind == "approval" and instance.requester_id == employee.id:
        return False
    return not _is_about(db, task, instance, employee)


def _is_about(db: Session, task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal) -> bool:
    """The response is about the caller, who is then asked nothing of it, but
    for what the workflow asks a sender and they are that too. Also when they
    already had the task before that was so."""
    submission = _submission(db, instance)
    return (
        submission is not None and submission.subject_employee_id == employee.id and not repository.is_senders(task)
    )


def _is_over(task: WorkflowTask) -> bool:
    """The assignee has it by a delegation that is over or gone. Access ends
    with that, not when the job comes by (workflows/returns.py)."""
    if task.delegated_from_id is None:
        return repository.DELEGATION_GONE in (task.trace or {})
    held = task.delegation
    return held is None or held.ended_at is not None or held.ends_at <= _now()


def _is_theirs(db: Session, task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal) -> bool:
    """The caller is asked to do it, or did it. Not once somebody else settled
    it: the response may change after that."""
    if _is_about(db, task, instance, employee):
        return False
    if task.decided_by == employee.id:
        return True
    if task.opened_at is None:
        return False  # their turn hasn't come, or never did
    if task.status == "open" and _is_over(task):
        return False
    if task.assignee_id is not None:
        return task.assignee_id == employee.id and task.status != "cancelled"
    return task.status == "open" and _in_pool(db, task, instance, employee)


def _has_ended(instance: WorkflowInstance) -> bool:
    return instance.status not in ("running", "waiting")


def _opens(task: WorkflowTask, instance: WorkflowInstance) -> bool:
    """To be asked still gives access: the workflow runs, and no delegation is over."""
    return not _has_ended(instance) and not _is_over(task)


def _reads(
    db: Session, task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal, *, theirs: bool
) -> bool:
    """Whether a task that is `theirs` opens the response. After that only to
    who may review the response anyway."""
    return theirs and (_opens(task, instance) or _may_review(db, instance, employee))


def _is_sender(submission: Optional[Submission], instance: WorkflowInstance, employee: EmployeePrincipal) -> bool:
    """The caller sent the response. On an anonymous one only their own token
    tells, so it may change what they themselves see, and nothing anyone else does."""
    return instance.requester_id == employee.id or (
        submission is not None and submissions_service.is_owner(submission, employee)
    )


def _get(db: Session, task_id: int, employee: EmployeePrincipal) -> tuple[WorkflowTask, WorkflowInstance]:
    """Not there for who the response is about, unless they sent it or may
    review it."""
    task = repository.get_task(db, task_id, employee.organisation_id)
    instance = workflows_repository.get_instance(db, task.instance_id, employee.organisation_id) if task else None
    if task is None or instance is None:
        raise AppError(404, "workflow_tasks.not_found")
    submission = _submission(db, instance)
    if submission is not None and submissions_service.is_kept_from_subject(db, submission, employee):
        raise AppError(404, "workflow_tasks.not_found")
    return task, instance


def _readable(
    db: Session, task_id: int, employee: EmployeePrincipal
) -> tuple[WorkflowTask, WorkflowInstance, bool]:
    """The task, and whether it is the caller's."""
    task, instance = _get(db, task_id, employee)
    theirs = _is_theirs(db, task, instance, employee)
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


def _names_sender(task: WorkflowTask, instance: WorkflowInstance) -> bool:
    """On an anonymous response, a name on it would say who sent that, or
    leave only a few: the task is the sender's own, or the workflow knew who
    they were (context.hides_sender). Then it is so whatever rule found its
    person. Somebody found by the sender tells at once who that is, and for
    anybody else it tells that their delegation wasn't followed, which it isn't
    when the delegate sent the response (approvals._delegate). The audit log
    goes by the same rule (audit.repository)."""
    return repository.is_senders(task) or instance.requester_id is not None


def _hides_delegator(task: WorkflowTask, *, anonymous: bool) -> bool:
    """Whose task it was, before it went to a delegate, would say who sent an
    anonymous response: also to the delegate. It was given before the form
    became anonymous, as nothing about an anonymous response is."""
    trace = task.trace or {}
    return anonymous and (repository.is_forgotten(task) or "requester" in (trace.get("kind"), trace.get("of")))


def _is_paused(task: WorkflowTask) -> bool:
    return task.status == "open" and task.paused_at is not None


def _is_mine(task: WorkflowTask, employee: EmployeePrincipal) -> bool:
    """The caller has it, or it waits for somebody like them to take it."""
    if task.assignee_id is not None:
        return task.assignee_id == employee.id and not (task.status == "open" and _is_over(task))
    return task.role_id is not None and (task.role_id, task.unit_id) == (employee.role_id, employee.unit_id)


def _form_id(task: WorkflowTask, version: Optional[WorkflowVersion]) -> Optional[int]:
    """The form that a form step asks for."""
    nodes = version.document.get("nodes", []) if version is not None and task.kind == "form" else []
    node = next((n for n in nodes if n.get("id") == task.node_id), {})
    return (node.get("config") or {}).get("form_id")


def _step_forms(
    db: Session, found: Iterable[tuple[WorkflowTask, WorkflowInstance]], organisation_id: int
) -> dict[int, Any]:
    """The forms that these form tasks ask for, by task id, with one query. One
    that is gone is missing."""
    asked = [(task, instance) for task, instance in found if task.kind == "form"]
    if not asked:
        return {}
    versions = workflows_repository.versions(db, (i.version_id for _, i in asked))
    wanted = {task.id: _form_id(task, versions.get(instance.version_id)) for task, instance in asked}
    forms = forms_repository.described(db, (i for i in wanted.values() if i is not None), organisation_id)
    return {task_id: forms[i] for task_id, i in wanted.items() if i in forms}


def _names_answerer(task: WorkflowTask, forms: dict[int, Any]) -> bool:
    """A name on it would say who sent the response of a form step, whose form
    is anonymous now or gone."""
    return task.kind == "form" and (task.id not in forms or behaviour.is_anonymous(forms[task.id]))


def _hides_name(
    task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal, *, anonymous: bool,
    forms: dict[int, Any],
) -> bool:
    """Not from the one whose name it is: they know the task is theirs.
    `forms`: _step_forms."""
    if _is_mine(task, employee):
        return False
    return (anonymous and _names_sender(task, instance)) or _names_answerer(task, forms)


def _told(
    task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal, *, anonymous: bool,
    forms: dict[int, Any], workflow_name: str,
) -> dict[str, Any]:
    """Its title and times, for a list too. Where the name on a form task is
    hidden, its times would find the response it got, whose sender that is.
    Where the workflow knew who sent an anonymous response, neither which step
    it came to is told, nor more than the day: the step before set the one, and
    the other could be matched with what somebody did then."""
    title, opened_at, due_at, overdue_at, decided_at = (
        task.title, task.opened_at, task.due_at, task.overdue_at, task.decided_at,
    )
    if not _is_mine(task, employee) and context.hides_sender(anonymous=anonymous, requester_id=instance.requester_id):
        title = workflow_name
        opened_at, due_at, overdue_at, decided_at = (
            context.by_day(at) for at in (opened_at, due_at, overdue_at, decided_at)
        )
    if task.kind == "form" and _hides_name(task, instance, employee, anonymous=anonymous, forms=forms):
        opened_at = due_at = overdue_at = decided_at = None
    return {
        "title": title, "opened_at": opened_at, "due_at": due_at, "overdue_at": overdue_at, "decided_at": decided_at,
    }


def _summary(
    task: WorkflowTask, instance: WorkflowInstance, names: dict[int, str], employee: EmployeePrincipal, *,
    workflow_name: str, form_name: Optional[str], anonymous: bool, forms: dict[int, Any],
) -> dict[str, Any]:
    hidden = _hides_name(task, instance, employee, anonymous=anonymous, forms=forms)
    return {
        **_told(task, instance, employee, anonymous=anonymous, forms=forms, workflow_name=workflow_name),
        "id": task.id, "kind": task.kind, "status": task.status, "instance_id": instance.id,
        "workflow_name": workflow_name, "form_name": form_name, "submission_id": instance.submission_id,
        "requester": None if anonymous else _ref(names, instance.requester_id),
        "assignee": None if hidden else _ref(names, task.assignee_id), "assignee_hidden": hidden,
        "on_behalf_of": (
            None if hidden or _hides_delegator(task, anonymous=anonymous) else _ref(names, task.delegated_from_id)
        ),
        "paused": _is_paused(task), "outcome": task.outcome,
    }


def list_tasks(
    db: Session, employee: EmployeePrincipal, *, everyone: bool, done: bool, limit: int, offset: int
) -> Page[TaskSummary]:
    if everyone and READ_ALL not in employee.permissions:
        raise AppError(403, "auth.permissions_missing", missing=READ_ALL)
    rows, total = repository.list_tasks(
        db, employee, everyone=everyone, done=done, limit=limit, offset=offset, now=_now(),
        kept=submissions_service.kept_from_subject(employee) if everyone else None,
    )
    names = _names(
        db, (
            i for r in rows
            for i in (r.WorkflowTask.assignee_id, r.WorkflowTask.delegated_from_id, r.WorkflowInstance.requester_id)
        ),
        employee.organisation_id,
    )
    forms = _step_forms(db, ((r.WorkflowTask, r.WorkflowInstance) for r in rows), employee.organisation_id)
    items = [
        TaskSummary(**_summary(
            r.WorkflowTask, r.WorkflowInstance, names, employee, workflow_name=r.workflow_name, form_name=r.form_name,
            anonymous=r.type is None or behaviour.is_anonymous(r), forms=forms,
        ))
        for r in rows
    ]
    return Page(items=items, total=total, limit=limit, offset=offset)


def _shown_fields(submission: Submission) -> list[Any]:
    """The questions a task shows, in order: those the respondent was shown."""
    form = as_answered(submission)
    answers = submission.answers or {}
    path = submissions_service.path_of(
        form, answers, submission.hidden_fields, submissions_service.respondent_of(submission)
    )
    skipped = logic.not_shown_ids(form, path)
    return [f for f in logic.ordered_fields(form) if f.type not in DISPLAY_TYPES and str(f.id) not in skipped]


def _request(db: Session, submission: Submission, locale: str) -> TaskRequest:
    """What was answered, without the right answers or the marks."""
    answers = submission.answers or {}
    names = lookup_labeller(db, submission.form.organisation_id, locale)

    def label(field: Any) -> Optional[str]:
        """Of a list or branch picker: neither names a person. The labeller
        gives the code itself back when it stands for nothing any more."""
        code = answers.get(str(field.id))
        config = read_config(field.type, field.config) if field.type == "lookup" else None
        if config is None or config.source not in ("list", "branch") or not isinstance(code, str) or not code:
            return None
        found = names(field, code)
        return str(found) if found != code else None

    # the exact time could tell who sent an anonymous one
    told = not _is_anonymous(submission)
    return TaskRequest(
        submission_id=submission.id, submitted_at=submission.submitted_at if told else None,
        edited_at=submission.edited_at if told else None,
        answers=[
            RequestAnswer(
                field_id=f.id, key=f.key, question=f.question, type=f.type, options=f.options,
                config=respondent_config(f.type, f.config), answer=answers.get(str(f.id)), label=label(f),
            )
            for f in _shown_fields(submission)
        ],
    )


def shown_files(db: Session, submission_id: int, employee: EmployeePrincipal) -> set[int]:
    """The ids of the files that a task of the caller's shows them, in the
    answers to a response; none without such a task (workflows:read is not
    enough), or once it isn't theirs any more or the workflow has ended. Who
    may review the response opens them without it. The files service asks this
    before it opens one: the ids are what the answers say, so it still checks
    that a file belongs to the response."""
    found = repository.submission_tasks(db, submission_id, employee.organisation_id)
    instance = next((i for task, i in found if _opens(task, i) and _is_theirs(db, task, i, employee)), None)
    submission = _submission(db, instance) if instance is not None else None
    if submission is None:
        return set()
    answers = submission.answers or {}
    named = [v for f in _shown_fields(submission) if f.type == "file" for v in file_items(answers.get(str(f.id)))]
    ids = {v.get("file_id") for v in named if isinstance(v, dict)}
    return {i for i in ids if isinstance(i, int)}


def _conditions(instance: WorkflowInstance, route: list[dict[str, str]]) -> list[PassedCondition]:
    """Without those that went by another response: the caller may read this one."""
    passed = []
    for step in route:
        node = _node(instance, step["node"])
        if context.reads_other_answers(node, child=instance.parent_id is not None):
            continue
        branches = (node.get("config") or {}).get("branches") or []
        branch = next((b for b in branches if b.get("id") == step["port"]), None)
        passed.append(PassedCondition(
            node_id=step["node"], title=node.get("name") or "",
            branch=(branch.get("label") or branch["id"]) if branch else None,
            when=branch.get("when") if branch else None,
        ))
    return passed


def _why(
    db: Session, task: WorkflowTask, instance: WorkflowInstance, *, anonymous: bool, conditions: bool,
    people: bool = True,
) -> TaskWhy:
    """`conditions`: whether the caller may read those on the way; `people`:
    whether whom it was meant for."""
    trace, organisation_id = task.trace or {}, instance.organisation_id
    if anonymous and trace.get("of") == "requester":
        # their managers and their unit would say who sent it
        trace = {k: v for k, v in trace.items() if k not in ("path", "unit_id")}
    moves = trace.get("reassigned") or []
    # Sent before the form was made anonymous, so the workflow knew who it was
    was_named = anonymous and instance.requester_id is not None and task.kind != "revision"
    if was_named:
        # an escalation went to the head of their unit: neither to nor from whom
        to_head = {i + 1 for i, m in enumerate(moves) if m["by"] is None}
        moves = [
            {**m, "from": None} if i in to_head else m for i, m in enumerate(moves) if m["by"] is not None
        ]
        if "requester" in (trace.get("kind"), trace.get("of")):
            # "their manager" next to who that is leaves only that person's
            # reports, and "their unit's HR" only one unit: no rule, and not
            # who it meant at first
            trace, moves = {}, [{**m, "from": None} for m in moves]
    path = trace.get("path") or []
    if not people:
        path, moves = [], []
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
        # The rules a request is judged by aren't shown to who sent it. They can
        # read the sender's unit, role or id, and the branch says what held. Nor
        # to who only looks after the workflows: the branch tells of the answers
        conditions=(
            _conditions(instance, trace.get("route") or [])
            if conditions and task.kind != "revision" and not was_named else []
        ),
        reassigned=[
            Reassignment(
                from_employee=_ref(names, m["from"]), to_employee=_ref(names, m["to"]), by=_ref(names, m["by"]),
                at=m["at"],
            )
            for m in moves
        ],
    )


def _form_step(task: WorkflowTask, instance: WorkflowInstance, forms: dict[int, Any]) -> Optional[FormStep]:
    form_id = _form_id(task, instance.version)
    if form_id is None:
        return None
    return FormStep(form_id=form_id, form_name=forms[task.id].name if task.id in forms else None)


def _answer_status(db: Session, task: WorkflowTask) -> Optional[str]:
    """How the response that a form task got stands. Once it is sent, the task
    closes with the next run of the job (finish_form)."""
    if task.answer_submission_id is None:
        return None
    answer = submissions_repository.get_submission(db, task.answer_submission_id)
    return answer.status if answer is not None else None


def _read(
    db: Session, task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal, *, theirs: bool,
    locale: str,
) -> TaskRead:
    submission = _submission(db, instance)
    config = _node(instance, task.node_id).get("config") or {}
    names = _names(
        db, [task.assignee_id, task.delegated_from_id, instance.requester_id], employee.organisation_id
    )
    anonymous = _is_anonymous(submission)
    sender = _is_sender(submission, instance, employee)
    is_open = _is_open(task, instance) and not (sender and task.kind == "approval")
    reads = _reads(db, task, instance, employee, theirs=theirs)
    forms, answer = _step_forms(db, [(task, instance)], employee.organisation_id), _answer_status(db, task)
    sent = answer in submissions_service.FINALIZED
    hidden = _hides_name(task, instance, employee, anonymous=anonymous, forms=forms)
    # the title is kept from others then, and these are the same step's (_told)
    told = _is_mine(task, employee) or not context.hides_sender(
        anonymous=anonymous, requester_id=instance.requester_id
    )
    return TaskRead(
        **_summary(
            task, instance, names, employee,
            workflow_name=repository.workflow_name(db, instance.workflow_id, employee.organisation_id),
            form_name=submission.form.name if submission is not None else None,
            anonymous=anonymous, forms=forms,
        ),
        instructions=(config.get("instructions") or "") if told else "",
        mode=config.get("mode") if task.kind == "approval" else None,
        comment_required_on_reject=bool(config.get("comment_required_on_reject")),
        returns_on_reject=task.kind == "approval" and config.get("on_reject") == "return",
        can_claim=is_open and theirs and task.assignee_id is None,
        can_decide=is_open and theirs and task.kind in ("approval", "task"),
        can_resubmit=is_open and theirs and task.kind == "revision",
        can_answer=is_open and theirs and task.kind == "form" and not sent,
        can_reassign=(
            _may_reassign(task, instance) and not sent and REASSIGN in employee.permissions
            and (not _could_be_about_someone(submission) or _may_review(db, instance, employee))
        ),
        can_pause=is_open and _may_pause(task, employee, theirs=theirs) and _has_time_left(task),
        can_resume=is_open and _may_pause(task, employee, theirs=theirs) and _is_paused(task),
        comment=task.comment if theirs else None,
        form_step=None if hidden else _form_step(task, instance, forms),
        answer_submission_id=(
            task.answer_submission_id
            if theirs and task.assignee_id == employee.id and (sent or answer == "in_progress") else None
        ),
        why=_why(
            db, task, instance, anonymous=anonymous, conditions=reads and not sender,
            people=not hidden,
        ),
        request=_request(db, submission, locale) if reads and submission is not None else None,
    )


def get_task(db: Session, task_id: int, employee: EmployeePrincipal, locale: str) -> TaskRead:
    task, instance, theirs = _readable(db, task_id, employee)
    return _read(db, task, instance, employee, theirs=theirs, locale=locale)


def _rejected_rounds(instance: WorkflowInstance, tasks: list[WorkflowTask]) -> set[int]:
    """The rounds in which an approval came to a rejection, not only a vote for one."""
    rounds: dict[int, list[WorkflowTask]] = {}
    for task in tasks:
        rounds.setdefault(task.round, []).append(task)
    return {
        number for number, asked in rounds.items() if asked[0].kind == "approval" and approvals.settle(
            (_node(instance, asked[0].node_id).get("config") or {}).get("mode") or "any", [t.outcome for t in asked],
        ) == "rejected"
    }


def get_history(db: Session, task_id: int, employee: EmployeePrincipal) -> list[HistoryEntry]:
    """Everything the workflow asked anyone, oldest first. Comments are for
    those it asks, while it runs; who sent the response reads only why it was
    rejected, whatever they were asked themselves, and of a rejection that
    didn't return it to them only what was written since senders are told.
    One's own can always be read."""
    task, instance, theirs = _readable(db, task_id, employee)
    tasks = repository.instance_tasks(db, instance.id, employee.organisation_id)
    names = _names(
        db, (i for t in tasks for i in (t.assignee_id, t.delegated_from_id, t.decided_by)), employee.organisation_id
    )

    submission = _submission(db, instance)
    anonymous, sender = _is_anonymous(submission), _is_sender(submission, instance, employee)
    # what others wrote is on no page of a reviewer's either
    running = _opens(task, instance)
    rejected = _rejected_rounds(instance, tasks) if sender else set()
    about = {
        "anonymous": anonymous, "forms": _step_forms(db, ((t, instance) for t in tasks), employee.organisation_id),
    }
    workflow_name = repository.workflow_name(db, instance.workflow_id, employee.organisation_id)

    def person(entry: WorkflowTask, employee_id: Optional[int]) -> Optional[Ref]:
        return None if _hides_name(entry, instance, employee, **about) else _ref(names, employee_id)

    def shown(entry: WorkflowTask) -> bool:
        if not theirs or entry.decided_by == employee.id:
            return theirs
        if not sender:
            return running
        config = _node(instance, entry.node_id).get("config") or {}
        return entry.outcome == "rejected" and entry.round in rejected and (
            config.get("on_reject") == "return" or repository.sender_may_read(entry.decided_at)
        )

    return [
        HistoryEntry(
            task_id=t.id, kind=t.kind, status=t.status, round=t.round, assignee=person(t, t.assignee_id),
            assignee_hidden=_hides_name(t, instance, employee, **about),
            on_behalf_of=None if _hides_delegator(t, anonymous=anonymous) else person(t, t.delegated_from_id),
            paused=_is_paused(t), decided_by=person(t, t.decided_by), outcome=t.outcome,
            comment=t.comment if shown(t) else None,
            **_told(t, instance, employee, **about, workflow_name=workflow_name),
        )
        for t in tasks
    ]


# --- doing -----------------------------------------------------------------------


def _ensure_theirs(db: Session, task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal) -> None:
    if _is_theirs(db, task, instance, employee):
        return
    if task.status == "open" and _in_pool(db, task, instance, employee):
        raise AppError(409, "workflow_tasks.already_claimed")
    if task.status == "cancelled" and task.opened_at is not None and task.assignee_id == employee.id:
        raise AppError(409, "workflow_tasks.closed")  # settled while they had it open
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
    if _is_sender(submission, instance, employee):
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


def _close_others(tasks: list[WorkflowTask]) -> None:
    """The step is settled: whoever hasn't decided is no longer asked."""
    for other in tasks:
        if other.status in repository.UNFINISHED:
            other.status = "cancelled"


def _finish(task: WorkflowTask, employee: EmployeePrincipal, *, outcome: str, key: str, comment: Optional[str]) -> None:
    task.status, task.outcome, task.comment = "done", outcome, comment
    task.assignee_id = task.decided_by = employee.id
    task.decided_at, task.decision_key = _now(), key


def _saved(
    db: Session, task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal, *, locale: str,
    theirs: bool = True,
) -> TaskRead:
    announce(db, instance)  # whose it is, or how it stands, may have changed
    db.flush()
    read = _read(db, task, instance, employee, theirs=theirs, locale=locale)
    db.commit()
    return read


def _take(db: Session, task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal) -> None:
    _ensure_not_own(db, task, instance, employee)
    task.assignee_id, task.claimed_at = employee.id, _now()
    record(db, instance, "workflow.task_claimed", source="api", actor_id=employee.id, task_id=task.id, node=task.node_id)


def claim(db: Session, task_id: int, employee: EmployeePrincipal, locale: str) -> TaskRead:
    """Takes a task that is for anyone with the caller's role in their unit.
    One that is already the caller's stays theirs."""
    task, instance, _ = _locked(db, task_id, employee)
    _ensure_theirs(db, task, instance, employee)
    _ensure_open(task, instance)
    if task.assignee_id is None:
        _take(db, task, instance, employee)
    return _saved(db, task, instance, employee, locale=locale)


def answer(db: Session, task_id: int, employee: EmployeePrincipal) -> AnswerStarted:
    """The caller's attempt at the form of a form step, theirs to go on with or
    a new one. A task for their role becomes theirs with it."""
    task, instance, _ = _locked(db, task_id, employee)
    _ensure_theirs(db, task, instance, employee)
    if task.kind != "form":
        raise AppError(409, "workflow_tasks.not_a_form")
    _ensure_open(task, instance)
    if _answer_status(db, task) in submissions_service.FINALIZED:
        raise AppError(409, "workflow_tasks.already_answered")
    if task.assignee_id is None:
        _take(db, task, instance, employee)
    form_id, about = _node(instance, task.node_id)["config"]["form_id"], _submission(db, instance)
    if not approvals.can_ask_by_name(
        db, form_id=form_id, about_form_id=about.form_id if about is not None else None,
        requester_id=instance.requester_id, organisation_id=employee.organisation_id,
    ):
        raise AppError(409, "workflow_tasks.form_anonymous")  # since it was asked: the task would say who sent it
    submission = submissions_service.start_submission(db, form_id=form_id, principal=employee, asked=True)
    if submission.user_id != employee.id:
        raise AppError(409, "workflow_tasks.form_anonymous")  # since it was asked: the task would say who sent it
    # sent from another tab just now: its event could be handled before this is saved
    if submissions_repository.lock_status(db, submission.id) != "in_progress":
        raise AppError(409, "submissions.locked", status="submitted")
    # a form has one open attempt per person, and a response answers one task
    if any(t.id != task.id for t in repository.open_form_tasks(db, submission.id, employee.organisation_id)):
        raise AppError(409, "workflow_tasks.answer_other_first")
    task.answer_submission_id = submission.id
    started = AnswerStarted(submission_id=submission.id, form_id=submission.form_id)
    db.commit()
    return started


def finish_form(db: Session, submission_id: int, organisation_id: int, *, source: str) -> None:
    """This response was sent: the form task it answers is done and its
    workflow goes on. Nothing when there is none, or it was given to somebody
    else since. For the outbox handler, whose event is `source`. No commit."""
    for found in repository.open_form_tasks(db, submission_id, organisation_id):
        task_id, instance_id, round_ = found.id, found.instance_id, found.round
        instance = workflows_repository.get_instance(db, instance_id, organisation_id)
        if instance is None:
            continue
        if instance.submission_id is not None:
            submissions_repository.lock_submission(db, instance.submission_id)
        instance = workflows_repository.lock_instance(db, instance_id, organisation_id)
        tasks = repository.round_tasks(db, instance_id, organisation_id, round_) if instance else []
        task = next((t for t in tasks if t.id == task_id), None)
        answer = submissions_repository.get_submission(db, submission_id)
        if (
            task is None or not _is_open(task, instance) or task.answer_submission_id != submission_id
            or answer is None or answer.status not in submissions_service.FINALIZED
            or answer.form is None or answer.form.organisation_id != organisation_id
            or answer.user_id is None or answer.user_id != task.assignee_id
        ):
            continue
        task.status, task.outcome, task.decided_by, task.decided_at = "done", "done", answer.user_id, _now()
        about = _submission(db, instance)
        if answer.anonymised_at is not None or (about is not None and about.anonymised_at is not None):
            # retention has been at one of them and doesn't come back: nothing joins the two
            task.answer_submission_id = None
        _close_others(tasks)
        wake(instance, _now())
        record(db, instance, "workflow.task_answered", source=source, task_id=task.id, node=task.node_id)


def decide(
    db: Session, task_id: int, payload: TaskDecision, employee: EmployeePrincipal, locale: str
) -> TaskRead:
    """Approves, rejects or marks as done. Once that settles the step, those
    who haven't decided are no longer asked and the workflow goes on."""
    task, instance, tasks = _locked(db, task_id, employee)
    _ensure_theirs(db, task, instance, employee)
    if _done_before(task, employee, payload.decision_key, payload.outcome):
        return _saved(db, task, instance, employee, locale=locale)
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
        _close_others(tasks)
    if settled is not None or mode == "sequential":  # the engine asks the next one
        wake(instance, _now())
    record(
        db, instance, "workflow.task_decided", source="api", actor_id=employee.id, task_id=task.id,
        node=task.node_id, outcome=payload.outcome, settled=settled,
    )
    return _saved(db, task, instance, employee, locale=locale)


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
    _ensure_theirs(db, task, instance, employee)
    submission = _ensure_returned(db, task, instance, employee)
    _ensure_open(task, instance)
    return submission.id


def resubmit(
    db: Session, task_id: int, payload: TaskResubmit, employee: EmployeePrincipal, locale: str
) -> TaskRead:
    """Saves the returned response's new answers, checked like any edit
    (T2.2.11), and starts the same instance over from its first step."""
    task, instance, _ = _locked(db, task_id, employee)
    _ensure_theirs(db, task, instance, employee)
    submission = _ensure_returned(db, task, instance, employee)
    if _done_before(task, employee, payload.decision_key, "resubmitted"):
        return _saved(db, task, instance, employee, locale=locale)
    _ensure_open(task, instance)
    submissions_service.apply_edit(db, submission, payload.answers, actor=employee, returned=True)
    _finish(task, employee, outcome="resubmitted", key=payload.decision_key, comment=None)
    wake(instance, _now())
    # as with submission.edited: the log mustn't name who sent an anonymous response
    actor = None if context.is_anonymous(submission) else employee.id
    record(db, instance, "workflow.task_resubmitted", source="api", actor_id=actor, task_id=task.id, node=task.node_id)
    return _saved(db, task, instance, employee, locale=locale)


def _may_pause(task: WorkflowTask, employee: EmployeePrincipal, *, theirs: bool) -> bool:
    """Whose task it is, once somebody has it, and whoever looks after what
    runs and may see the tasks of others."""
    return (theirs and task.assignee_id == employee.id) or {READ_ALL, REASSIGN} <= set(employee.permissions)


def _has_time_left(task: WorkflowTask) -> bool:
    """Its deadline can still be stopped."""
    return task.due_at is not None and task.paused_at is None and task.overdue_at is None and task.due_at > _now()


def _to_pause(
    db: Session, task_id: int, employee: EmployeePrincipal
) -> tuple[WorkflowTask, WorkflowInstance, list[WorkflowTask]]:
    """The task, held, and the open ones of its round with a deadline: the
    clock is the step's, and the same for everyone it asks."""
    task, instance, tasks = _locked(db, task_id, employee)
    if not _may_pause(task, employee, theirs=_is_theirs(db, task, instance, employee)):
        raise AppError(404, "workflow_tasks.not_found")
    _ensure_open(task, instance)
    _ensure_not_own(db, task, instance, employee)
    return task, instance, [t for t in tasks if t.status == "open" and t.due_at is not None]


def _after_pause(
    db: Session, task: WorkflowTask, instance: WorkflowInstance, employee: EmployeePrincipal, *, locale: str
) -> TaskRead:
    return _saved(
        db, task, instance, employee, locale=locale, theirs=_is_theirs(db, task, instance, employee)
    )


def pause(db: Session, task_id: int, employee: EmployeePrincipal, locale: str) -> TaskRead:
    """Stops the clock of the step's deadline: no reminder and no escalation
    until somebody resumes it, whoever has the task by then."""
    task, instance, clocked = _to_pause(db, task_id, employee)
    if not _is_paused(task):
        if task.due_at is None:
            raise AppError(409, "workflow_tasks.no_deadline")
        if not _has_time_left(task):
            raise AppError(409, "workflow_tasks.deadline_passed")
        now = _now()
        for one in clocked:
            one.paused_at = now
        record(
            db, instance, "workflow.deadline_paused", source="api", actor_id=employee.id, task_id=task.id,
            node=task.node_id,
        )
    return _after_pause(db, task, instance, employee, locale=locale)


def _moved(step: Step, at: datetime, paused_at: datetime, now: datetime) -> datetime:
    """This moment, later by the time that passed on the deadline's own clock
    while it stood still."""
    if step.node.config.deadline.clock == "calendar":
        return at + (now - paused_at)
    passed = working_time_between(step.calendar, paused_at, now)
    # none: one at closing time would become the next opening
    return add_working_time(step.calendar, at, passed) if passed else at


def resume(db: Session, task_id: int, employee: EmployeePrincipal, locale: str) -> TaskRead:
    """Lets the clock go on, with as much time left as when it stopped."""
    task, instance, clocked = _to_pause(db, task_id, employee)
    if _is_paused(task):
        step, now = step_at(db, instance, task.node_id), _now()
        try:
            for one in clocked:
                if one.paused_at is None:
                    continue
                one.due_at = _moved(step, one.due_at, one.paused_at, now)
                if one.timer_at is not None:
                    one.timer_at = _moved(step, one.timer_at, one.paused_at, now)
                one.paused_at = None
        except (ValueError, OverflowError):
            # the calendar has changed, and never has that much working time
            raise AppError(409, "workflow_tasks.deadline_unreachable") from None
        record(
            db, instance, "workflow.deadline_resumed", source="api", actor_id=employee.id, task_id=task.id,
            node=task.node_id, due_at=task.due_at.isoformat(),
        )
    return _after_pause(db, task, instance, employee, locale=locale)


def _may_reassign(task: WorkflowTask, instance: WorkflowInstance) -> bool:
    # a returned response is only its sender's to change
    return (
        task.kind != "revision" and task.status in repository.UNFINISHED
        and instance.status in ("waiting", "running") and instance.round == task.round
    )


def _could_be_about_someone(submission: Optional[Submission]) -> bool:
    """For who may not review the response, its tasks then can't be moved: a
    person refused for that would be the one it is about. On an anonymous
    response it goes by what its form asks: that the sender did name somebody
    isn't told, where a form leaves it to them."""
    if submission is None:
        return False
    if submission.subject_employee_id is not None:
        return True
    return _is_anonymous(submission) and subjects.modes(submission.form)[0] != "off"


def _may_review(db: Session, instance: WorkflowInstance, employee: EmployeePrincipal) -> bool:
    """They may already read the response and its files, as a reviewer of the
    form (files.service asks the same). That they sent it doesn't count: a task
    they gave themselves for that alone would tell who sent an anonymous one."""
    submission = _submission(db, instance)
    if submission is None:
        return employee.is_admin
    if not form_access.can_review(employee, submission.form):
        return False
    if results_service.reviews_whole_organisation(employee, submission.form):
        return True
    return submissions_service.counted_unit(db, submission) in results_service.visible_units(employee)


def reassign(
    db: Session, task_id: int, payload: TaskReassign, employee: EmployeePrincipal, locale: str
) -> TaskRead:
    """Gives an unfinished task to an active employee the caller can find by
    name (shared/lookup): the answer names them, and to ask for anyone else is
    like asking for nobody. Not to oneself, unless one may read the response
    anyway: a task opens it. Nor to who the response is about, so one about
    somebody is given on only by who may read it."""
    task, instance, tasks = _locked(db, task_id, employee)
    submission = _submission(db, instance)
    may_review = _may_review(db, instance, employee)
    # before anything is said of the person asked for
    if not _may_reassign(task, instance) or (_could_be_about_someone(submission) and not may_review):
        raise AppError(409, "workflow_tasks.not_reassignable")
    # sent already: given to somebody else, finish_form would pass the answer over
    answer_id = task.answer_submission_id
    if answer_id is not None and submissions_repository.lock_status(db, answer_id) in submissions_service.FINALIZED:
        raise AppError(409, "workflow_tasks.not_reassignable")
    target, before = payload.employee_id, task.assignee_id
    if target != employee.id and not employees_repository.names_in_organisation(
        db, [target], employee.organisation_id, unit_ids=scope.employee_units(employee)
    ):
        raise AppError(422, "workflow_tasks.assignee_invalid")
    # Given to somebody by name, it is no longer the sender's own task. On an
    # anonymous response that also goes for the one who has it: with nothing
    # changed, the answer would say whose it was
    anonymous = _is_anonymous(submission)
    forms = _step_forms(db, [(task, instance)], employee.organisation_id)
    if target != before or (anonymous and _names_sender(task, instance)) or _names_answerer(task, forms):
        if target == employee.id and not may_review:
            raise AppError(403, "workflow_tasks.reassign_to_self")
        if not employees_repository.active_ids_in_organisation(db, [target], employee.organisation_id):
            raise AppError(422, "workflow_tasks.assignee_invalid")
        # not told on an anonymous response, where it would say who sent it:
        # they are refused when they decide
        if (
            task.kind == "approval" and target == instance.requester_id and not anonymous
        ):
            raise AppError(422, "workflow_tasks.assignee_is_requester")
        if submission is not None and target == submission.subject_employee_id:
            raise AppError(422, "workflow_tasks.assignee_is_subject")
        # one vote each. Retention takes out who has voted (and the trace), so
        # then nobody can say whether it would be their second
        if any(t.status == "done" and repository.is_forgotten(t) for t in tasks):
            raise AppError(409, "workflow_tasks.not_reassignable")
        others = [t for t in tasks if t is not task and t.status != "cancelled"]
        # on an anonymous response nobody is told whose the hidden ones are.
        # Where each has a vote, any of them could be this person's: then to nobody
        asked = [
            t for t in others if not (anonymous and _names_sender(t, instance))
        ]
        if task.kind == "approval" and len(asked) < len(others) and _node(
            instance, task.node_id
        )["config"].get("mode", "any") != "any":
            raise AppError(409, "workflow_tasks.not_reassignable")
        if any(approvals.has_seat(t, target) for t in asked):
            raise AppError(422, "workflow_tasks.already_asked")
        approvals.give(task, target, by=employee.id)
        record(
            db, instance, "workflow.task_reassigned", source="api", actor_id=employee.id, task_id=task.id,
            node=task.node_id, from_employee=before, to_employee=target,
        )
        if task.status == "open":  # otherwise they are told when their turn comes
            messages.handed_over(step_at(db, instance, task.node_id), task)
    return _saved(
        db, task, instance, employee, locale=locale, theirs=_is_theirs(db, task, instance, employee)
    )
