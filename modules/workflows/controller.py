from typing import Optional

from sqlalchemy.orm import Session

from common.dto import Page
from modules.auth.dto import EmployeePrincipal

from . import catalogue, service, templates as workflow_templates
from .catalogue import NodeTypeRead
from .templates import TemplateRead
from .dto import (
    AffectedRead, CheckRead, FormFieldsRead, InputsRead, ReferencesRead,
    SimulationRead, SimulationRequest, VersionRead, VersionSummary, WorkflowCreate, WorkflowRead,
    WorkflowSummary, WorkflowUpdate,
)


def node_types() -> list[NodeTypeRead]:
    return catalogue.node_types()


def templates(locale: str) -> list[TemplateRead]:
    return workflow_templates.templates(locale)


def list_workflows(
    db: Session, employee: EmployeePrincipal, *, status: Optional[str], q: Optional[str], limit: int, offset: int
) -> Page[WorkflowSummary]:
    return service.list_workflows(db, employee, status=status, q=q, limit=limit, offset=offset)


def create_workflow(db: Session, payload: WorkflowCreate, employee: EmployeePrincipal, locale: str) -> WorkflowRead:
    return service.create_workflow(db, payload, employee, locale)


def get_workflow(db: Session, workflow_id: int, employee: EmployeePrincipal) -> WorkflowRead:
    return service.get_workflow(db, workflow_id, employee)


def update_workflow(
    db: Session, workflow_id: int, payload: WorkflowUpdate, employee: EmployeePrincipal, *,
    if_match: Optional[str], locale: str,
) -> WorkflowRead:
    return service.update_workflow(db, workflow_id, payload, employee, if_match=if_match, locale=locale)


def check_workflow(db: Session, workflow_id: int, employee: EmployeePrincipal, locale: str) -> CheckRead:
    return CheckRead(issues=service.check_workflow(db, workflow_id, employee, locale))


def affected_by_form(db: Session, form_id: int, employee: EmployeePrincipal, locale: str) -> AffectedRead:
    return service.affected_by_form(db, form_id, employee, locale)


def simulate_workflow(
    db: Session, workflow_id: int, payload: SimulationRequest, employee: EmployeePrincipal, locale: str
) -> SimulationRead:
    return service.simulate_workflow(db, workflow_id, payload, employee, locale)


def publish_workflow(
    db: Session, workflow_id: int, employee: EmployeePrincipal, *, if_match: Optional[str], locale: str
) -> WorkflowRead:
    return service.publish_workflow(db, workflow_id, employee, if_match=if_match, locale=locale)


def retire_workflow(db: Session, workflow_id: int, employee: EmployeePrincipal) -> WorkflowRead:
    return service.retire_workflow(db, workflow_id, employee)


def list_versions(db: Session, workflow_id: int, employee: EmployeePrincipal) -> list[VersionSummary]:
    return service.list_versions(db, workflow_id, employee)


def get_version(db: Session, workflow_id: int, number: int, employee: EmployeePrincipal) -> VersionRead:
    return service.get_version(db, workflow_id, number, employee)


def get_references(
    db: Session, workflow_id: int, employee: EmployeePrincipal, *, version: Optional[int]
) -> ReferencesRead:
    return service.get_references(db, workflow_id, employee, version=version)


def get_inputs(db: Session, workflow_id: int, employee: EmployeePrincipal) -> InputsRead:
    return service.get_inputs(db, workflow_id, employee)


def get_form_fields(db: Session, form_id: int, employee: EmployeePrincipal) -> FormFieldsRead:
    return service.get_form_fields(db, form_id, employee)
