from typing import ContextManager, Optional

from fastapi import APIRouter, Depends, Header, Query, Request, status
from sqlalchemy.orm import Session

from common import at_once, i18n
from common.decorator.permission import require_permission
from common.dto import CleanStr, Page
from config import WorkflowsEnv
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .catalogue import NodeTypeRead
from .dto import (
    AffectedRead,
    CheckRead,
    FormFieldsRead,
    InputsRead,
    ReferencesRead,
    SimulationRead,
    SimulationRequest,
    VersionRead,
    VersionSummary,
    WorkflowCreate,
    WorkflowRead,
    WorkflowStatus,
    WorkflowSummary,
    WorkflowUpdate,
)
from .templates import TemplateRead

# The organisation is always the caller's, from the token.
router = APIRouter(prefix="/workflows", tags=["workflows"])

SIMULATIONS_PER_MINUTE = WorkflowsEnv.WORKFLOW_SIMULATIONS_PER_MINUTE
CHECKS_PER_MINUTE = WorkflowsEnv.WORKFLOW_CHECKS_PER_MINUTE


def _check_turn(employee: EmployeePrincipal) -> ContextManager[None]:
    return at_once.turn(employee.organisation_id, "check", rate=(f"workflow-check:{employee.id}", CHECKS_PER_MINUTE))


@router.get("", response_model=Page[WorkflowSummary])
@require_permission("workflows:read")
def list_workflows(
    status: Optional[WorkflowStatus] = None,
    q: Optional[CleanStr] = Query(default=None, max_length=120),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The organisation's workflows, last changed first. `q` searches their names."""
    return controller.list_workflows(db, employee, status=status, q=q, limit=limit, offset=offset)


@router.post("", response_model=WorkflowRead, status_code=status.HTTP_201_CREATED)
@require_permission("workflows:update")
def create_workflow(
    payload: WorkflowCreate, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.create_workflow(db, payload, employee, i18n.request_locale(request))


# before /{workflow_id}, which would take "node-types" for an id
@router.get("/node-types", response_model=list[NodeTypeRead])
@require_permission("workflows:read")
def node_types(employee: EmployeePrincipal = Depends(current_employee)):
    """Every kind of node, with its ports, its schema and a sample."""
    return controller.node_types()


@router.get("/templates", response_model=list[TemplateRead])
@require_permission("workflows:read")
def templates(request: Request, employee: EmployeePrincipal = Depends(current_employee)):
    """Documents to start from, in the caller's language. Create one with POST /workflows;
    `choose` is what must be filled in before it can be published.
    The leave form also needs date questions with the keys start_date and end_date."""
    return controller.templates(i18n.request_locale(request))


@router.get("/form-fields/{form_id}", response_model=FormFieldsRead)
@require_permission("workflows:read")
def get_form_fields(
    form_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The questions and hidden fields of a form's published version, for the
    rule editor. Never the right answers, the points or the form's own rules."""
    return controller.get_form_fields(db, form_id, employee)


@router.get("/affected-by-form/{form_id}", response_model=AffectedRead)
@require_permission("workflows:read")
def affected_by_form(
    form_id: int, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """What the form's published version breaks: live workflows that use it and
    now have issues, and dashboards (with dashboards:read) with a chart on a
    question that is gone. Ask after publishing a form."""
    with _check_turn(employee):
        return controller.affected_by_form(db, form_id, employee, i18n.request_locale(request))


@router.get("/{workflow_id}", response_model=WorkflowRead)
@require_permission("workflows:read")
def get_workflow(
    workflow_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.get_workflow(db, workflow_id, employee)


@router.patch("/{workflow_id}", response_model=WorkflowRead)
@require_permission("workflows:update")
def update_workflow(
    workflow_id: int, payload: WorkflowUpdate, request: Request,
    # the draft_etag the editor last read; required, and an older one is a 409
    if_match: Optional[str] = Header(default=None),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Changes the draft. What runs doesn't change until it's published."""
    return controller.update_workflow(
        db, workflow_id, payload, employee, if_match=if_match, locale=i18n.request_locale(request)
    )


@router.post("/{workflow_id}/check", response_model=CheckRead)
@require_permission("workflows:read")
def check_workflow(
    workflow_id: int, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """What the saved draft still needs before it can be published."""
    with _check_turn(employee):
        return controller.check_workflow(db, workflow_id, employee, i18n.request_locale(request))


@router.post("/{workflow_id}/simulate", response_model=SimulationRead)
@require_permission("workflows:update")
def simulate_workflow(
    workflow_id: int, payload: SimulationRequest, request: Request,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Walks the draft, or `document` in its place, as a response with these
    answers would: the steps, whom they ask and where it ends. Nothing is
    saved, sent or logged."""
    rate = (f"workflow-simulate:{employee.id}", SIMULATIONS_PER_MINUTE)
    with at_once.turn(employee.organisation_id, "simulation", rate=rate):
        return controller.simulate_workflow(db, workflow_id, payload, employee, i18n.request_locale(request))


@router.post("/{workflow_id}/publish", response_model=WorkflowRead)
@require_permission("workflows:publish")
def publish_workflow(
    workflow_id: int, request: Request,
    if_match: Optional[str] = Header(default=None),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Makes the draft the next version and turns the workflow on. Refused,
    with the list of what to fix, while the draft doesn't pass the checks."""
    with _check_turn(employee):
        return controller.publish_workflow(
            db, workflow_id, employee, if_match=if_match, locale=i18n.request_locale(request)
        )


@router.post("/{workflow_id}/retire", response_model=WorkflowRead)
@require_permission("workflows:publish")
def retire_workflow(
    workflow_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Starts nothing new. What already runs goes on."""
    return controller.retire_workflow(db, workflow_id, employee)


@router.get("/{workflow_id}/references", response_model=ReferencesRead)
@require_permission("workflows:read")
def get_references(
    workflow_id: int,
    # a published version; without it, the draft
    version: Optional[int] = Query(default=None),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The names of the forms, roles, units, employees, workflows and data tables it refers to by id."""
    return controller.get_references(db, workflow_id, employee, version=version)


@router.get("/{workflow_id}/inputs", response_model=InputsRead)
@require_permission("workflows:read")
def get_inputs(
    workflow_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """The fields that the live version reads, for the step of another workflow
    that starts it. 409 when it isn't live."""
    return controller.get_inputs(db, workflow_id, employee)


@router.get("/{workflow_id}/versions", response_model=list[VersionSummary])
@require_permission("workflows:read")
def list_versions(
    workflow_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """What was published, newest first."""
    return controller.list_versions(db, workflow_id, employee)


@router.get("/{workflow_id}/versions/{number}", response_model=VersionRead)
@require_permission("workflows:read")
def get_version(
    workflow_id: int, number: int,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.get_version(db, workflow_id, number, employee)
