"""Who may read one record's history: anyone who may open the record.

Each kind of record is checked with its own module's read rules (the same
functions its GET endpoint uses), so a record the caller can't open is 404
or 403 here too. Returns the organisation the record belongs to, which the
history is then limited to, and which entries must not show their values.

The modules are imported inside the functions: they import the audit
service themselves, to record their changes.
"""

from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

from sqlalchemy.orm import Session

from common.errors import AppError
from modules.auth.dto import EmployeePrincipal

from . import repository as audit_repository
from .model import AuditEvent

# What is shown of an entry about a run of a workflow whose response is
# anonymous now. Everything else can narrow down who sent it: which way the
# conditions went, how many were asked, who that was, why nobody was found.
# So a new detail stays out until somebody adds it here
ANONYMOUS_RUN_DATA = frozenset({
    "source", "workflow_id", "version", "submission_id", "step", "outcome", "settled", "returned", "resubmitted",
})


# which way a condition went, which tells of the answers it read
CONDITION_DATA = frozenset({"port", "branch_index"})
# why somebody wasn't asked: that the response is about them, or that they sent
# it. Left out whatever it says, or its absence would say that
REASON_DATA = frozenset({"missing", "reason"})
# what came of a step on a data table: that it has such a row, or hasn't. Which
# columns were filled, or wouldn't take a value, is only said when it had one
TABLE_DATA = frozenset({"result", "columns", "column_count", "column"})
# from and to whom a task was given, or by which delegation, whose own entry names both
ANSWERER_DATA = frozenset({"from_employee", "to_employee", "delegation_id"})


@dataclass(frozen=True)
class RecordAccess:
    organisation_id: int
    # entries of these actions are listed, but their values are not shown
    masked_actions: frozenset[str] = frozenset()
    # it is about a response that is anonymous now: its entries don't say who
    # sent it (service._page)
    anonymous: bool = False


def _require(employee: EmployeePrincipal, permission: str) -> None:
    if not employee.is_admin and permission not in (employee.permissions or []):
        raise AppError(403, "auth.permissions_missing", missing=permission)


def _role(db: Session, employee: EmployeePrincipal, record_id: int) -> RecordAccess:
    from modules.roles import service

    _require(employee, "roles:read")
    return RecordAccess(service.get_role(db, record_id, employee.organisation_id).organisation_id)


def _employee(db: Session, employee: EmployeePrincipal, record_id: int) -> RecordAccess:
    from modules.employees import service

    _require(employee, "employees:read")
    found = service.get_employee(db, record_id, employee.organisation_id, employee.assigned_unit_ids)
    return RecordAccess(found.organisation_id)


def _unit(db: Session, employee: EmployeePrincipal, record_id: int) -> RecordAccess:
    from modules.units import service

    _require(employee, "units:read")
    return RecordAccess(service.get_unit(db, record_id, employee.organisation_id).organisation_id)


def _form(db: Session, employee: EmployeePrincipal, record_id: int) -> RecordAccess:
    from modules.forms import access, service

    form = service.get_form_for_employee(db, record_id, employee)
    # readers who may not see correct answers (respondents with forms:read)
    # see that the answer key changed, not what it changed to
    masked = frozenset() if access.can_see_answers(employee, form) else frozenset({"form.answer_key_changed"})
    return RecordAccess(form.organisation_id, masked)


def _submission(db: Session, employee: EmployeePrincipal, record_id: int) -> RecordAccess:
    """A response's history (grading, overrides, its review: T2.10.13), for
    the form's reviewers. Another organisation's response is a 404."""
    from modules.forms import access, behaviour
    from modules.submissions import repository, service

    submission = repository.get_submission(db, record_id)
    form = submission.form if submission is not None else None
    if form is None or form.organisation_id != employee.organisation_id:
        raise AppError(404, "submissions.not_found")
    if not access.can_review(employee, form):
        raise AppError(403, "submissions.view_denied")
    # another unit's response, for a unit's reviewer (M5)
    service.ensure_in_reviewer_units(db, submission, employee)
    # an anonymous response's edits are its respondent's: entries written
    # before edits stopped naming them must not name them either
    anonymous = service.is_anonymous_row(submission) or behaviour.is_anonymous(form)
    return RecordAccess(form.organisation_id, anonymous=anonymous)


def _organisation(db: Session, employee: EmployeePrincipal, record_id: int) -> RecordAccess:
    from modules.organisations import service

    return RecordAccess(service.get_organisation(db, record_id, viewer=employee).id)


def _workflow_instance(db: Session, employee: EmployeePrincipal, record_id: int) -> RecordAccess:
    """What one run of a workflow did (E3.4)."""
    from modules.workflows import repository

    _require(employee, "workflows:read")
    instance = repository.get_instance(db, record_id, employee.organisation_id)
    if instance is None:
        raise AppError(404, "workflows.instance_not_found")
    # an entry from before the form was made anonymous names who sent it
    from modules.submissions import repository as submissions_repository
    from modules.submissions import service as submissions_service
    from modules.workflows import context

    submission = None
    if instance.submission_id is not None:
        submission = submissions_repository.get_submission(db, instance.submission_id)
    if submission is not None and submissions_service.is_kept_from_subject(db, submission, employee):
        raise AppError(404, "workflows.instance_not_found")
    anonymous = submission is not None and context.is_anonymous(submission)
    return RecordAccess(instance.organisation_id, anonymous=anonymous)


CHECKS: dict[str, Callable[[Session, EmployeePrincipal, int], RecordAccess]] = {
    "role": _role,
    "employee": _employee,
    "unit": _unit,
    "form": _form,
    "organisation": _organisation,
    "submission": _submission,
    "workflow_instance": _workflow_instance,
}


def check(db: Session, employee: EmployeePrincipal, entity_type: str, record_id: int) -> RecordAccess:
    rule = CHECKS.get(entity_type)
    if rule is None:
        raise AppError(404, "audit.no_history", entity_type=entity_type)
    return rule(db, employee, record_id)


def _response_of(row: AuditEvent) -> Any:
    """The response an entry that could name its sender is about; None: there is none."""
    if row.entity_type == "workflow_instance":
        # always written, null for a run without a response. Without it: unknown
        return (row.data or {}).get("submission_id", "unknown")
    return row.entity_id if row.action in audit_repository.RESPONDENT_ACTIONS else None


def anonymous_rows(db: Session, rows: Sequence[AuditEvent], organisation_id: Optional[int]) -> frozenset[int]:
    """The entries on a page that are about a response that is anonymous now,
    by the same rule as a record's history, with one query for the page. One
    whose response is gone is treated as anonymous: nobody can tell any more."""
    from modules.forms import behaviour
    from modules.submissions import service

    about = {row.id: _response_of(row) for row in rows}
    wanted = {i for i in about.values() if isinstance(i, int)}
    named = {
        r.id for r in audit_repository.responses(db, wanted, organisation_id=organisation_id)
        if not (service.is_anonymous_row(r) or behaviour.is_anonymous(r))
    }
    return frozenset(row_id for row_id, response in about.items() if response is not None and response not in named)


def sender_rows(
    db: Session, rows: Sequence[AuditEvent], anonymous: frozenset[int], organisation_id: Optional[int]
) -> frozenset[int]:
    """Those of the `anonymous` entries whose actor says who sent the response:
    what only the sender can do, and what was done in a task that was theirs or
    went to somebody found by them. At most one query for the page."""
    about = [row for row in rows if row.id in anonymous]
    of_task = {row.id: (row.data or {}).get("task_id") for row in about if row.action in audit_repository.TASK_ACTIONS}
    others = audit_repository.tasks_of_others(
        db, {i for i in of_task.values() if isinstance(i, int)}, organisation_id=organisation_id
    )
    return frozenset(
        row.id for row in about
        if row.action in audit_repository.RESPONDENT_ACTIONS or (row.id in of_task and of_task[row.id] not in others)
    )


def answerer_rows(
    db: Session, rows: Sequence[AuditEvent], organisation_id: Optional[int]
) -> frozenset[int]:
    """The entries on a page whose names say who sent the response of a form
    step: who took its task or paused it, and from and to whom it was given, once that form
    is anonymous or gone (as workflow_tasks.service._names_answerer). At most
    two queries for the page."""
    from modules.forms import behaviour
    from modules.forms import repository as forms_repository

    about = {
        row.id: (row.data or {}).get("task_id") for row in rows
        if row.action in (*audit_repository.FORM_TASK_ACTIONS, *audit_repository.MOVED_ACTIONS)
    }
    if organisation_id is None or not about:
        return frozenset(about)
    asked = audit_repository.form_tasks(
        db, {i for i in about.values() if isinstance(i, int)}, organisation_id=organisation_id
    )
    if not asked:
        return frozenset()
    form_of = {t.id: (_node(t.document, t.node_id).get("config") or {}).get("form_id") for t in asked}
    forms = forms_repository.described(db, (i for i in form_of.values() if i is not None), organisation_id)
    hidden = {i for i, form in form_of.items() if form not in forms or behaviour.is_anonymous(forms[form])}
    return frozenset(row_id for row_id, task_id in about.items() if task_id in hidden)


def _node(document: Any, node_id: Any) -> dict[str, Any]:
    return next((n for n in (document or {}).get("nodes", []) if n.get("id") == node_id), {})


def other_answers_rows(
    db: Session, rows: Sequence[AuditEvent], organisation_id: Optional[int]
) -> frozenset[int]:
    """The entries on a page about a condition that went by another response
    than the run's (workflows.context.reads_other_answers): nobody is told which
    way, as on a task. Also when the run is gone. One query for the page, and
    none without such entries."""
    from modules.workflows import context

    about = {row.id: row for row in rows if passed_condition(row)}
    if organisation_id is None or not about:
        return frozenset(about)
    runs = {
        r.id: r for r in audit_repository.runs(
            db, {row.entity_id for row in about.values()}, organisation_id=organisation_id
        )
    }

    def tells(row: AuditEvent) -> bool:
        run = runs.get(row.entity_id)
        node = _node(run.document, (row.data or {}).get("node")) if run is not None else {}
        return not node or context.reads_other_answers(node, child=run.parent_id is not None)

    return frozenset(row_id for row_id, row in about.items() if tells(row))


def dated_rows(db: Session, rows: Sequence[AuditEvent], organisation_id: Optional[int]) -> frozenset[int]:
    """Those of these entries, all about an anonymous response, that say only
    the day: the workflow knew who sent it, and went on at the very time that
    somebody it found by them filled in a form."""
    from modules.workflows import context

    about = {row.id: row.entity_id for row in rows if row.entity_type == "workflow_instance"}
    if organisation_id is None or not about:
        return frozenset(about)
    others = {
        r.id for r in audit_repository.runs(db, set(about.values()), organisation_id=organisation_id)
        if not context.hides_sender(anonymous=True, requester_id=r.requester_id)
    }
    return frozenset(row_id for row_id, run in about.items() if run not in others)


def readable_table_rows(
    db: Session, rows: Sequence[AuditEvent], reader: Optional[EmployeePrincipal], organisation_id: Optional[int]
) -> frozenset[int]:
    """The entries on a page about a data table that the reader may read, in
    their own organisation. One query for the page, and none without such entries."""
    from modules.data_tables import service as data_tables

    about = {row.id: (row.data or {}).get("table_id") for row in rows if row.entity_type == "workflow_instance"}
    wanted = {i for i in about.values() if isinstance(i, int)}
    if not wanted or reader is None or reader.organisation_id != organisation_id:
        return frozenset()
    readable = data_tables.readable_ids(db, wanted, reader)
    return frozenset(row_id for row_id, table_id in about.items() if table_id in readable)


def passed_condition(row: AuditEvent) -> bool:
    """The entry of a step that chose a branch. A step of an unknown type counts."""
    return row.entity_type == "workflow_instance" and row.action == "workflow.step" and (
        (row.data or {}).get("node_type", "condition") == "condition"
    )


def _tells_reviewers(row: AuditEvent) -> bool:
    """Something in the entry is only for who may review the response."""
    return passed_condition(row) or (
        row.entity_type == "workflow_instance" and not REASON_DATA.isdisjoint(row.data or {})
    )


def unreviewed_rows(
    db: Session, rows: Sequence[AuditEvent], reader: Optional[EmployeePrincipal]
) -> frozenset[int]:
    """The entries on a page that must not say which way a condition went, nor
    why somebody wasn't asked: the reader may not review that response, or sent
    it themselves (as on a task: workflow_tasks.service). One query for the
    page, and none without such entries."""
    from modules.forms import access as form_access
    from modules.submissions import service

    about = {row.id: _response_of(row) for row in rows if _tells_reviewers(row)}
    if not about or reader is None:
        return frozenset(about)
    readable = audit_repository.readable_responses(
        db, {i for i in about.values() if isinstance(i, int)}, organisation_id=reader.organisation_id,
        every_form=form_access.can_review_all(reader), reader_id=reader.id, conditions=service.reviewer_conditions(reader),
    )
    return frozenset(row_id for row_id, response in about.items() if response not in readable)
