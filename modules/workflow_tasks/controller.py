from sqlalchemy.orm import Session

from common.dto import Page
from modules.auth.dto import EmployeePrincipal
from modules.submissions import controller as submissions_controller
from modules.submissions.dto import RespondentForm

from . import service
from .dto import AnswerStarted, HistoryEntry, TaskDecision, TaskRead, TaskReassign, TaskResubmit, TaskSummary


def list_tasks(
    db: Session, employee: EmployeePrincipal, *, everyone: bool, done: bool, limit: int, offset: int
) -> Page[TaskSummary]:
    return service.list_tasks(db, employee, everyone=everyone, done=done, limit=limit, offset=offset)


def get_task(db: Session, task_id: int, employee: EmployeePrincipal, locale: str) -> TaskRead:
    return service.get_task(db, task_id, employee, locale)


def get_history(db: Session, task_id: int, employee: EmployeePrincipal) -> list[HistoryEntry]:
    return service.get_history(db, task_id, employee)


def get_form(db: Session, task_id: int, employee: EmployeePrincipal) -> RespondentForm:
    submission_id = service.returned_submission_id(db, task_id, employee)
    return submissions_controller.get_respondent_form(db, submission_id, employee, returned=True)


def claim(db: Session, task_id: int, employee: EmployeePrincipal, locale: str) -> TaskRead:
    return service.claim(db, task_id, employee, locale)


def answer(db: Session, task_id: int, employee: EmployeePrincipal) -> AnswerStarted:
    return service.answer(db, task_id, employee)


def decide(
    db: Session, task_id: int, payload: TaskDecision, employee: EmployeePrincipal, locale: str
) -> TaskRead:
    return service.decide(db, task_id, payload, employee, locale)


def resubmit(
    db: Session, task_id: int, payload: TaskResubmit, employee: EmployeePrincipal, locale: str
) -> TaskRead:
    return service.resubmit(db, task_id, payload, employee, locale)


def pause(db: Session, task_id: int, employee: EmployeePrincipal, locale: str) -> TaskRead:
    return service.pause(db, task_id, employee, locale)


def resume(db: Session, task_id: int, employee: EmployeePrincipal, locale: str) -> TaskRead:
    return service.resume(db, task_id, employee, locale)


def reassign(
    db: Session, task_id: int, payload: TaskReassign, employee: EmployeePrincipal, locale: str
) -> TaskRead:
    return service.reassign(db, task_id, payload, employee, locale)
