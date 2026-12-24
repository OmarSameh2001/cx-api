"""Who may read one record's history: anyone who may open the record.

Each kind of record is checked with its own module's read rules (the same
functions its GET endpoint uses), so a record the caller can't open is 404
or 403 here too. Returns the organisation the record belongs to, which the
history is then limited to, and which entries must not show their values.

The modules are imported inside the functions: they import the audit
service themselves, to record their changes.
"""

from dataclasses import dataclass
from typing import Callable

from sqlalchemy.orm import Session

from common.errors import AppError
from modules.auth.dto import EmployeePrincipal


@dataclass(frozen=True)
class RecordAccess:
    organisation_id: int
    # entries of these actions are listed, but their values are not shown
    masked_actions: frozenset[str] = frozenset()
    # entries of these actions are listed without who made them or from where
    # (an anonymous respondent's own changes)
    actor_hidden_actions: frozenset[str] = frozenset()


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
    hidden = frozenset({"submission.edited"}) if anonymous else frozenset()
    return RecordAccess(form.organisation_id, actor_hidden_actions=hidden)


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
    from modules.workflows import context

    submission = None
    if instance.submission_id is not None:
        submission = submissions_repository.get_submission(db, instance.submission_id)
    anonymous = submission is not None and context.is_anonymous(submission)
    hidden = frozenset({"workflow.task_resubmitted"}) if anonymous else frozenset()
    return RecordAccess(instance.organisation_id, actor_hidden_actions=hidden)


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
