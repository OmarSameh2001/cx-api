"""Steps that ask people (E3.5): approvals and tasks, and forms (E4.1).

Coming to such a node, the engine makes one task per person (WorkflowTask) and
the instance waits. Deciding is a request (modules/workflow_tasks): it saves
the decision, and once `settle` has an answer wakes the instance. The engine
then runs the same node again, which reads what was decided and goes on.

Who is asked, by mode:
- any: whoever decides first decides. A role is one task that anyone holding
  it in the unit can take.
- all, majority, sequential: everyone meant has a vote of their own, also
  each one who holds a role. Sequential asks one at a time, in order.

Whoever sent the response never approves it, and whoever it is about is never
asked anything of it, unless a step is for its sender and that is them. In
"any" a rule that finds nobody
is passed over while another finds someone; in the other modes the step fails,
as an approval that was asked for would be missing.

A rejection leaves by "rejected", or with on_reject "return" becomes a task
for the requester. Once they send the response again, the workflow starts over
from its first step: an approval given for the old answers doesn't stand.

A form step is a task whose work is a response to another form. It is done once
that is sent (handlers.py), and its rules read the answers from there.

Who is away can have named somebody to do their tasks (E4.2): one that opens
then goes to them instead (_delegate).

A deadline (E3.6) counts from when a task opens, so in "sequential" each turn
has its own. A returned response has none.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, Sequence

from sqlalchemy.orm import Session

from common.services.business_time import add_business_minutes, business_minutes
from modules.delegations import repository as delegations_repository
from modules.employees import repository as employees_repository
from modules.forms import behaviour
from modules.forms import repository as forms_repository
from modules.submissions import service as submissions_service
from modules.workflow_tasks import repository as tasks_repository
from modules.workflow_tasks.model import WorkflowTask

from . import context, messages, people
from .document import Deadline
from .steps import Go, Restart, Result, Step, StepFailed, Wait, record

# more than this is a mistake in the rule, not an approval
MAX_ASKED = 100


def _now() -> datetime:
    return datetime.now(timezone.utc)


def settle(mode: str, outcomes: Sequence[Optional[str]]) -> Optional[str]:
    """What the decisions so far come to, None while it is still open.
    `outcomes` has one per person asked, None where they haven't decided."""
    given = [o for o in outcomes if o is not None]
    if mode == "any":
        return given[0] if given else None
    approved, rejected = given.count("approved"), given.count("rejected")
    if mode == "majority":
        needed = len(outcomes) // 2 + 1  # more than half: a tie isn't enough
        if approved >= needed:
            return "approved"
        return "rejected" if rejected > len(outcomes) - needed else None
    # all and sequential: one rejection settles it
    if rejected:
        return "rejected"
    return "approved" if outcomes and approved == len(outcomes) else None


# --- asking ----------------------------------------------------------------------


def able(found: people.Found, rule: Any, *, excluded: Optional[int], subject: Optional[int]) -> list[int]:
    """Those a rule found who may be asked."""
    return [i for i in found.employees if i != excluded and (i != subject or rule.kind == "requester")]


def _seats(step: Step, rules: list[Any], mode: str, *, excluded: Optional[int], code: str) -> tuple[list[dict], list[dict]]:
    return seats_of(
        lambda rule: people.find(step.db, rule, step.data, organisation_id=step.instance.organisation_id),
        rules, mode, excluded=excluded, subject=step.data["subject"]["id"], code=code,
    )


def seats_of(
    find: Callable[[Any], people.Found], rules: list[Any], mode: str, *, excluded: Optional[int],
    subject: Optional[int], code: str,
) -> tuple[list[dict], list[dict]]:
    """Who to ask, each with why, and the rules that found nobody. `find`:
    who a rule means (the simulator has its own)."""
    seats: list[dict] = []
    missing: list[dict] = []
    taken: set[int] = set()
    for index, rule in enumerate(rules):
        found = find(rule)
        asked = able(found, rule, excluded=excluded, subject=subject)
        if not asked:
            reason = found.reason or ("own_request" if excluded in found.employees else "about_them")
            missing.append({"rule": index, "kind": rule.kind, "reason": reason})
            continue
        trace = {
            "rule": index, **rule.model_dump(exclude_none=True), "path": list(found.path),
            **({"unit_id": found.unit_id} if found.unit_id is not None else {}),
        }
        if rule.kind == "role" and mode == "any":
            seats.append({"role_id": rule.role_id, "unit_id": found.unit_id, "trace": trace})
            continue
        for employee_id in asked:
            if employee_id not in taken:  # two rules can mean the same person
                taken.add(employee_id)
                seats.append({"assignee_id": employee_id, "trace": trace})
    if not seats or (missing and mode != "any"):
        raise StepFailed(code, {"missing": missing})
    if len(seats) > MAX_ASKED:
        raise StepFailed("too_many_people")
    return seats, missing


def _times(step: Step, deadline: Deadline, start: datetime) -> tuple[datetime, datetime]:
    """When it is due, and when the deadline job first looks at it: at the
    reminder, which is a part of the same time on the same clock."""
    def after(percent: int) -> datetime:
        if deadline.clock == "calendar":
            return start + timedelta(**{deadline.unit: deadline.amount}) * percent / 100
        minutes = business_minutes(step.calendar, deadline.amount, deadline.unit)
        return add_business_minutes(step.calendar, start, max(1, minutes * percent // 100))

    try:
        due = after(100)
        return due, due if deadline.remind_at_percent is None else min(after(deadline.remind_at_percent), due)
    except (ValueError, OverflowError):
        # the calendar never has that much working time
        raise StepFailed("deadline_unreachable") from None


def _ask_now(step: Step, tasks: list[WorkflowTask]) -> None:
    """Starts the clock of these tasks, which open together, and tells their people."""
    deadline = step.node.config.deadline
    if deadline is not None:
        due_at, timer_at = _times(step, deadline, tasks[0].opened_at)
        for task in tasks:
            task.due_at, task.timer_at = due_at, timer_at
    messages.asked(step, tasks)


def _open(step: Step, kind: str, seats: list[dict], *, one_at_a_time: bool = False) -> list[WorkflowTask]:
    """Starts a round: the tasks, and the instance waiting for them."""
    instance, now = step.instance, _now()
    instance.round = instance.step_number + 1  # this step's number, so never used before
    route = instance.route or []
    tasks = [
        WorkflowTask(
            organisation_id=instance.organisation_id, instance_id=instance.id, node_id=step.node.id,
            title=step.node.name, round=instance.round, position=i, kind=kind,
            status="pending" if one_at_a_time and i else "open",
            opened_at=None if one_at_a_time and i else now,
            assignee_id=seat.get("assignee_id"), role_id=seat.get("role_id"), unit_id=seat.get("unit_id"),
            trace={**seat["trace"], "route": route},
        )
        for i, seat in enumerate(seats)
    ]
    tasks_repository.add_tasks(step.db, tasks)
    return tasks


def has_seat(task: WorkflowTask, employee_id: int) -> bool:
    """This person is asked by it, themselves or through a delegate: nobody is
    asked twice in a round, as each has one vote."""
    return task.status != "cancelled" and employee_id in (task.assignee_id, task.delegated_from_id)


def _delegate(step: Step, opening: list[WorkflowTask], tasks: list[WorkflowTask]) -> None:
    """Gives each of these tasks, which open now, to whoever does its person's
    tasks at the moment. One that can't go to them stays where it is, and nobody
    is told why: it could be that the response is about the delegate. For that
    nothing about an anonymous response goes to anybody: that it stayed would
    say who sent it, as with an escalation (deadlines._head).

    Not one that is its person's as the sender, nor one an admin gave them by
    name, nor a role's, which others can take. A delegate's own delegate isn't
    asked. `tasks`: the whole round."""
    instance = step.instance
    able = [
        t for t in opening
        if t.assignee_id is not None and not tasks_repository.is_senders(t)
        and t.trace and not t.trace.get("reassigned")
    ]
    if not able or instance.submission_id is None or context.is_anonymous(step.submission):
        return
    found = delegations_repository.in_force(
        step.db, {t.assignee_id for t in able}, instance.organisation_id, workflow_id=instance.workflow_id, now=_now(),
    )
    if not found:
        return
    for task in able:
        delegation = found.get(task.assignee_id)
        if delegation is None:
            continue
        to = delegation.delegate_id
        if (
            not _is_active(step, to) or to == step.data["subject"]["id"]
            or (task.kind == "approval" and to == step.data["requester"]["id"])
            or any(has_seat(t, to) for t in tasks)
        ):
            continue
        task.delegated_from_id, task.delegation_id, task.assignee_id = task.assignee_id, delegation.id, to
        record(
            step.db, instance, "workflow.task_delegated", task_id=task.id, node=task.node_id,
            from_employee=task.delegated_from_id, to_employee=to, delegation_id=delegation.id,
        )


def _ask(step: Step, kind: str, rules: list[Any], mode: str, *, excluded: Optional[int], code: str) -> Wait:
    seats, missing = _seats(step, rules, mode, excluded=excluded, code=code)
    tasks = _open(step, kind, seats, one_at_a_time=mode == "sequential")
    opening = [t for t in tasks if t.status == "open"]
    _delegate(step, opening, tasks)
    _ask_now(step, opening)
    return Wait({"tasks": len(tasks), "mode": mode, **({"missing": missing} if missing else {})})


def give(task: WorkflowTask, employee_id: int, *, by: Optional[int]) -> None:
    """Makes it this person's alone, no longer anyone's with the role, nor done
    for somebody else. Its deadline stays. `by`: who gave it, None when its deadline did."""
    trace = task.trace or {}
    move = {"from": task.assignee_id, "to": employee_id, "by": by, "at": _now().isoformat()}
    kept = {k: v for k, v in trace.items() if k != "escalated"}
    # escalated: to the head, by its deadline
    task.trace = {
        **kept, "reassigned": [*(trace.get("reassigned") or []), move], **({"escalated": True} if by is None else {}),
    }
    task.assignee_id, task.role_id, task.unit_id, task.claimed_at = employee_id, None, None, None
    task.delegated_from_id = task.delegation_id = None
    task.answer_submission_id = None  # what somebody else began to write is theirs


def _is_active(step: Step, employee_id: Optional[int]) -> bool:
    return employee_id is not None and bool(employees_repository.active_ids_in_organisation(
        step.db, [employee_id], step.instance.organisation_id
    ))


# --- the nodes -------------------------------------------------------------------


def _round(step: Step) -> list[WorkflowTask]:
    return tasks_repository.round_tasks(
        step.db, step.instance.id, step.instance.organisation_id, step.instance.round
    )


def _decided(step: Step, tasks: list[WorkflowTask], outcome: str) -> WorkflowTask:
    """Keeps the outcome for later rules: by whoever settled it."""
    last = max((t for t in tasks if t.outcome == outcome), key=lambda t: t.decided_at)
    step.instance.decisions = {**(step.instance.decisions or {}), step.node.id: {
        "outcome": outcome, "by": last.decided_by, "comment": last.comment,
        "at": last.decided_at.isoformat(),
    }}
    return last


def approval(step: Step) -> Result:
    config, instance = step.node.config, step.instance
    if instance.round is None:
        # None on an anonymous response: there it is checked when they decide
        requester = step.data["requester"]["id"]
        return _ask(step, "approval", config.approvers, config.mode, excluded=requester, code="no_approver")

    tasks = _round(step)
    if tasks and tasks[0].kind == "revision":
        return _resubmitted(step, tasks[0])
    outcome = settle(config.mode, [t.outcome for t in tasks])
    if outcome is None:
        return _next_in_line(step, tasks) if config.mode == "sequential" else Wait()
    if outcome == "rejected" and config.on_reject == "return":
        return _return(step)
    _decided(step, tasks, outcome)
    instance.round = None
    return Go(outcome)


def _next_in_line(step: Step, tasks: list[WorkflowTask]) -> Wait:
    if any(t.status == "open" for t in tasks):
        return Wait()
    turn = next((t for t in tasks if t.status == "pending"), None)
    reason = None
    if turn is None or not _is_active(step, turn.assignee_id):
        reason = "inactive"  # chosen when the round began, and deactivated or deleted since
    elif turn.assignee_id == step.data["subject"]["id"] and not tasks_repository.is_senders(turn):
        reason = "about_them"  # chosen before nobody was asked about themselves
    if reason is not None:
        raise StepFailed("no_approver", {"missing": [{
            "rule": turn.trace.get("rule") if turn is not None else None, "reason": reason,
        }]})
    turn.status, turn.opened_at = "open", _now()
    _delegate(step, [turn], tasks)
    _ask_now(step, [turn])
    return Wait({"task_id": turn.id})


def _return(step: Step) -> Wait:
    if step.instance.parent_id is not None:
        # the workflow that started this one worked with the old answers too
        raise StepFailed("return_in_sub")
    requester = step.data["requester"]["id"]
    if not _is_active(step, requester):
        raise StepFailed("requester_unavailable")
    [task] = _open(step, "revision", [{"assignee_id": requester, "trace": {"kind": "requester"}}])
    messages.returned(step, task)
    return Wait({"returned": True, "task_id": task.id})


def _resubmitted(step: Step, task: WorkflowTask) -> Result:
    if task.status != "done":
        return Wait()
    trigger = next(n for n in step.instance.version.document["nodes"] if n["type"] == "trigger")
    # worked out again: later rules read them, and the answers may be others now
    fields = {name: step.value(rule) for name, rule in (trigger["config"].get("fields") or {}).items()}
    if step.submission.review_status in ("approved", "rejected"):
        # it is asked for again, so what a step made of the old answers is open too
        submissions_service.apply_review_status(
            step.db, step.submission, status="in_review", workflow_instance_id=step.instance.id
        )
    step.instance.round = None
    return Restart(fields, {"resubmitted": True})


def task(step: Step) -> Result:
    """Something to do: whoever marks it as done first has done it."""
    instance = step.instance
    if instance.round is None:
        return _ask(step, "task", step.node.config.assignees, "any", excluded=None, code="no_assignee")
    tasks = _round(step)
    if settle("any", [t.outcome for t in tasks]) is None:
        return Wait()
    _decided(step, tasks, "done")
    instance.round = None
    return Go()


def can_ask_by_name(
    db: Session, *, form_id: int, about_form_id: Optional[int], requester_id: Optional[int], organisation_id: int,
) -> bool:
    """A task for this form may tie its response to the one the workflow is
    about: this form isn't anonymous, and neither is the other when the
    workflow knows who sent it. Both stay so until the transaction ends
    (forms.service._ensure_may_be_anonymous)."""
    held = forms_repository.hold_forms(db, {i for i in (form_id, about_form_id) if i is not None}, organisation_id)
    return may_tie(held.get(form_id), held.get(about_form_id), requester_id=requester_id)


def may_tie(form: Any, about: Any, *, requester_id: Optional[int]) -> bool:
    """can_ask_by_name for these two forms, None for one that is gone."""
    if form is not None and behaviour.is_anonymous(form):  # one that is gone fails for that
        return False
    return not context.hides_sender(
        anonymous=about is None or behaviour.is_anonymous(about), requester_id=requester_id
    )


def can_be_answered(form: Any) -> bool:
    """By an employee. `form`: of published_snapshots, None when it isn't there."""
    return form is not None and form.is_active and "employee" in (form.submitter_type or [])


def _ensure_form(step: Step) -> None:
    """It could be answered when the workflow was published, and may have changed since."""
    form_id, organisation_id = step.node.config.form_id, step.instance.organisation_id
    if not can_ask_by_name(
        step.db, form_id=form_id, about_form_id=step.submission.form_id, requester_id=step.instance.requester_id,
        organisation_id=organisation_id,
    ):
        raise StepFailed("form_anonymous")  # the task would say who sent it
    form = forms_repository.published_snapshots(step.db, [form_id], organisation_id).get(form_id)
    if not can_be_answered(form):
        raise StepFailed("form_unavailable")


def form(step: Step) -> Result:
    """Another form to fill in, by whoever of those asked sends it first."""
    instance = step.instance
    if instance.round is None:
        _ensure_form(step)
        return _ask(step, "form", [step.node.config.assignee], "any", excluded=None, code="no_assignee")
    tasks = _round(step)
    if settle("any", [t.outcome for t in tasks]) is None:
        return Wait()
    last = _decided(step, tasks, "done")
    if last.answer_submission_id is not None:
        # for Step.form_submissions; the answers stay where they are
        sent = {**instance.decisions[step.node.id], "submission_id": last.answer_submission_id}
        instance.decisions = {**instance.decisions, step.node.id: sent}
    instance.round = None
    return Go()
