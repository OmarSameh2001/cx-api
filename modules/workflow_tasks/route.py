from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query, Request
from sqlalchemy.orm import Session

from common import i18n
from common.decorator.permission import require_permission
from common.dto import Page
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee
from modules.submissions.dto import RespondentForm

from . import controller
from .dto import AnswerStarted, HistoryEntry, TaskDecision, TaskRead, TaskReassign, TaskResubmit, TaskSummary

# One's own tasks need no permission, like one's own bell: the service shows
# each person what they are asked, always within their own organisation.
router = APIRouter(prefix="/workflow-tasks", tags=["workflow-tasks"])

TaskId = Annotated[int, Path(ge=1, le=9_223_372_036_854_775_807)]


@router.get("", response_model=Page[TaskSummary])
def list_tasks(
    scope: Literal["mine", "all"] = "mine",
    status: Literal["open", "done"] = "open",
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The inbox: tasks for the caller or for their role in their unit,
    longest waiting first; `done`: what they decided. `all` is the whole
    organisation's and needs workflows:read."""
    return controller.list_tasks(db, employee, everyone=scope == "all", done=status == "done", limit=limit, offset=offset)


@router.get("/{task_id}", response_model=TaskRead)
def get_task(
    task_id: TaskId, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """With the response to decide on, and why it was routed here."""
    return controller.get_task(db, task_id, employee, i18n.request_locale(request))


@router.get("/{task_id}/history", response_model=list[HistoryEntry])
def get_history(
    task_id: TaskId, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Everything this run of the workflow asked anyone, oldest first."""
    return controller.get_history(db, task_id, employee)


@router.get("/{task_id}/form", response_model=RespondentForm)
def get_form(
    task_id: TaskId, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The form and answers of a response that was returned to the caller."""
    return controller.get_form(db, task_id, employee)


@router.post("/{task_id}/claim", response_model=TaskRead)
def claim(
    task_id: TaskId, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.claim(db, task_id, employee, i18n.request_locale(request))


@router.post("/{task_id}/answer", response_model=AnswerStarted)
def answer(
    task_id: TaskId, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Starts, or goes on with, the response a form task asks for. It is then
    saved and sent with the endpoints of /submissions, which ends the task."""
    return controller.answer(db, task_id, employee)


@router.post("/{task_id}/decide", response_model=TaskRead)
def decide(
    task_id: TaskId, payload: TaskDecision, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The same request sent again, with the same decision_key, changes nothing."""
    return controller.decide(db, task_id, payload, employee, i18n.request_locale(request))


@router.post("/{task_id}/resubmit", response_model=TaskRead)
def resubmit(
    task_id: TaskId, payload: TaskResubmit, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Sends a returned response again, with its new answers."""
    return controller.resubmit(db, task_id, payload, employee, i18n.request_locale(request))


@router.post("/{task_id}/pause", response_model=TaskRead)
def pause(
    task_id: TaskId, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Stops the clock of the step's deadline, for whoever has the task, or has
    workflows:read and workflows:publish (checked in the service). Paused already, nothing changes."""
    return controller.pause(db, task_id, employee, i18n.request_locale(request))


@router.post("/{task_id}/resume", response_model=TaskRead)
def resume(
    task_id: TaskId, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Lets the clock go on: the deadline moves by the time that passed on it."""
    return controller.resume(db, task_id, employee, i18n.request_locale(request))


@router.post("/{task_id}/reassign", response_model=TaskRead)
@require_permission("workflows:publish")
def reassign(
    task_id: TaskId, payload: TaskReassign, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.reassign(db, task_id, payload, employee, i18n.request_locale(request))
