"""Who and where a response is about (T2.5.1): the employee and the branch
(unit). Rules only; the queries are the employees and units repositories'.

A subject comes from one of two places:
- a signed prefilled link (forms.behaviour.Prefill): fixed, for any
  respondent, e.g. a QR code at a branch desk. Checked when the link is made
  and again when it's used; an employee or unit deleted since is dropped.
- a signed-in respondent's pick, when the form's subject settings ask for
  it. They may change it while the response is a draft.
Public respondents never pick: that would show them the staff list.

When only the employee is given, the branch is the employee's own unit at
the time. Results count a response under its subject unit (counted_unit).
"""
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.orm import Session

from common.errors import AppError
from modules.employees import repository as employees_repository
from modules.forms import behaviour
from modules.units import repository as units_repository

LINK, PICKED = "link", "picked"
# the branch of the kiosk tablet it was answered on (T2.10.18)
KIOSK = "kiosk"


@dataclass
class Subject:
    employee_id: Optional[int] = None
    unit_id: Optional[int] = None
    source: Optional[str] = None

    @property
    def empty(self) -> bool:
        return self.employee_id is None and self.unit_id is None


def modes(form) -> tuple[str, str]:
    """(employee mode, unit mode): "off", "optional" or "required"."""
    s = behaviour.settings_of(form).subject
    return (s.employee, s.unit) if s is not None else ("off", "off")


def asks(form) -> bool:
    """The form asks signed-in respondents to pick a subject."""
    return modes(form) != ("off", "off")


def _employee(db: Session, employee_id: int, organisation_id: int):
    employee = employees_repository.get_employee(db, employee_id)
    return employee if employee is not None and employee.organisation_id == organisation_id else None


def _unit(db: Session, unit_id: int, organisation_id: int):
    unit = units_repository.get_unit(db, unit_id)
    return unit if unit is not None and unit.organisation_id == organisation_id else None


def ensure_link_subject(
    db: Session, organisation_id: int, *, employee_id: Optional[int], unit_id: Optional[int]
) -> None:
    """For a prefilled link being made: both must be the organisation's."""
    if employee_id is not None and _employee(db, employee_id, organisation_id) is None:
        raise AppError(404, "forms.subject_employee_not_found")
    if unit_id is not None and _unit(db, unit_id, organisation_id) is None:
        raise AppError(404, "forms.subject_unit_not_found")


def from_link(db: Session, form, prefill: Optional[behaviour.Prefill]) -> Subject:
    """The subject a used link carries, still in the form's organisation."""
    if prefill is None:
        return Subject()
    org = form.organisation_id
    employee = _employee(db, prefill.subject_employee_id, org) if prefill.subject_employee_id else None
    unit = _unit(db, prefill.subject_unit_id, org) if prefill.subject_unit_id else None
    if unit is None and employee is not None:
        unit = _unit(db, employee.unit_id, org) if employee.unit_id else None
    subject = Subject(employee.id if employee else None, unit.id if unit else None)
    if not subject.empty:
        subject.source = LINK
    return subject


def pick_scope(db: Session, form) -> Optional[list[int]]:
    """The units a respondent picks a subject from: for a form meant for some
    units, those units and the ones under them (who it is about is someone
    there); None: the whole organisation, for a form meant for everyone."""
    targeted = list(form.assigned_to_units or [])
    if not targeted:
        return None
    return sorted(units_repository.descendants_in_organisation(db, targeted, form.organisation_id))


def picked(
    db: Session, form, *, employee_id: Optional[int], unit_id: Optional[int]
) -> Subject:
    """A signed-in respondent's choice, checked against the form's settings:
    only what the form asks for, active, in its organisation and among what
    subject_options offers (pick_scope)."""
    employee_mode, unit_mode = modes(form)
    if employee_id is not None and employee_mode == "off":
        raise AppError(422, "submissions.subject_not_asked")
    if unit_id is not None and unit_mode == "off":
        raise AppError(422, "submissions.subject_not_asked")
    org = form.organisation_id
    scope = pick_scope(db, form) if employee_id is not None or unit_id is not None else None
    employee = unit = None
    if employee_id is not None:
        employee = _employee(db, employee_id, org)
        if employee is None or not employee.is_active or (scope is not None and employee.unit_id not in scope):
            raise AppError(404, "submissions.subject_not_found")
    if unit_id is not None:
        unit = _unit(db, unit_id, org)
        if unit is None or not unit.is_active or (scope is not None and unit.id not in scope):
            raise AppError(404, "submissions.subject_not_found")
    if unit is None and employee is not None and employee.unit_id:
        unit = _unit(db, employee.unit_id, org)
    subject = Subject(employee.id if employee else None, unit.id if unit else None)
    if not subject.empty:
        subject.source = PICKED
    return subject


ANSWER = "answer"


def of(submission) -> Subject:
    return Subject(
        getattr(submission, "subject_employee_id", None), getattr(submission, "subject_unit_id", None),
        getattr(submission, "subject_source", None),
    )


def from_answers(db: Session, form, answers: dict, about: Subject) -> Subject:
    """The branch a picker question picked is the branch the response is
    about (T2.10.10), when the question says so and nothing else (a signed
    link, the respondent's own pick) already does."""
    from modules.forms.dto import branch_id_of, read_config

    if about.unit_id is not None:
        return about
    for f in getattr(form, "fields", []):
        if f.type != "lookup":
            continue
        config = read_config("lookup", f.config)
        if config is None or config.source != "branch" or not config.sets_subject:
            continue
        unit_id = branch_id_of(answers.get(str(f.id)))
        unit = _unit(db, unit_id, form.organisation_id) if unit_id is not None else None
        # an active branch, as a respondent's own pick must be (picked())
        if unit is not None and unit.type == "branch" and unit.is_active:
            return Subject(about.employee_id, unit.id, ANSWER)
    return about


def apply(submission, subject: Subject) -> None:
    submission.subject_employee_id = subject.employee_id
    submission.subject_unit_id = subject.unit_id
    submission.subject_source = subject.source


def ensure_complete(form, submission, *, prefix: str) -> None:
    """A required part is set before the response is handed in."""
    employee_mode, unit_mode = modes(form)
    if employee_mode == "required" and getattr(submission, "subject_employee_id", None) is None:
        raise AppError(422, f"{prefix}.subject_required")
    if unit_mode == "required" and getattr(submission, "subject_unit_id", None) is None:
        raise AppError(422, f"{prefix}.subject_required")


def names(submission) -> dict[str, Optional[str]]:
    """The subject's display names, for reviewers and the respondent."""
    employee = getattr(submission, "subject_employee", None)
    unit = getattr(submission, "subject_unit", None)
    return {
        "subject_employee_name": f"{employee.first_name} {employee.last_name}" if employee else None,
        "subject_unit_name": unit.name if unit else None,
    }
