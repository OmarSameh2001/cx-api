from typing import Literal, Optional

from common.dto import CleanStr
from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from sqlalchemy.orm import Session

from common import i18n
from common.decorator.permission import require_permission
from common.rate_limit import enforce
from common.dto import Page
from config import FormsEnv
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import (
    AssignedFormSummary,
    DryRunRead,
    DryRunRequest,
    FormCreate,
    FormRead,
    FormRegradeRead,
    FormSummary,
    FormUpdate,
    FormVersionDiff,
    FormVersionRead,
    FormVersionSummary,
    LogicCheckRead,
    LookupOption,
    PrefillLinkCreate,
    PrefillLinkRead,
)


router = APIRouter(prefix="/forms", tags=["forms"])


@router.get("", response_model=Page[FormSummary])
def list_forms(
    is_active: Optional[bool] = Query(default=None),
    is_archived: Optional[bool] = Query(default=None),
    submitter_type: Optional[str] = Query(default=None),
    created_by: Optional[int] = Query(default=None),
    name: Optional[CleanStr] = Query(default=None),
    form_type: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.list_forms(
        db,
        employee=employee,
        is_active=is_active,
        is_archived=is_archived,
        submitter_type=submitter_type,
        created_by=created_by,
        name=name,
        form_type=form_type,
        limit=limit,
        offset=offset,
    )


@router.get("/assigned-to-me", response_model=Page[AssignedFormSummary])
def list_assigned_to_me(
    my_status: Optional[str] = Query(default=None),
    name: Optional[CleanStr] = Query(default=None),
    form_type: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.list_assigned_to_me(
        db,
        employee=employee,
        my_status=my_status,
        name=name,
        form_type=form_type,
        limit=limit,
        offset=offset,
    )


@router.get("/{form_id}", response_model=FormRead)
def get_form(
    form_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    # employees only: customers have no organisation to scope the read to
    return controller.get_form(db, form_id, employee)


@router.post("", response_model=FormRead, status_code=status.HTTP_201_CREATED)
@require_permission("forms:create")
def create_form(
    payload: FormCreate,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.create_form(db, payload, employee)


@router.get("/{form_id}/lookup-options/{field_id}", response_model=list[LookupOption])
def lookup_options(
    form_id: int,
    field_id: int,
    request: Request,
    search: CleanStr = Query(default="", max_length=100),
    # the country an earlier question picked, for a city picker that follows it
    country: Optional[str] = Query(default=None, min_length=2, max_length=2),
    # instead of searching: the labels of these codes (an answer already given)
    codes: Optional[list[str]] = Query(default=None, max_length=50),
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """What a picker question offers (T2.10.10), for an employee answering
    the form or reading it."""
    return controller.lookup_options(
        db, form_id, field_id, employee, search=search, country=country, locale=i18n.request_locale(request),
        codes=codes,
    )


@router.patch("/{form_id}", response_model=FormRead)
def update_form(
    form_id: int,
    payload: FormUpdate,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
    # the draft_etag the editor last read: a save over a newer draft is a 409
    if_match: Optional[str] = Header(default=None),
):
    return controller.update_form(db, form_id, payload, employee, if_match=if_match)


@router.post(
    "/{form_id}/duplicate", response_model=FormRead, status_code=status.HTTP_201_CREATED
)
def duplicate_form(
    form_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.duplicate_form(db, form_id, employee)


@router.post("/{form_id}/activate", response_model=FormRead)
def activate_form(
    form_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.toggle_active(db, form_id, active=True, employee=employee)


@router.post("/{form_id}/deactivate", response_model=FormRead)
def deactivate_form(
    form_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.toggle_active(db, form_id, active=False, employee=employee)


@router.post("/{form_id}/reveal-results", response_model=FormRead)
def reveal_form_results(
    form_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.reveal_form_results(db, form_id, employee)


@router.post("/{form_id}/public-token", response_model=FormRead)
def rotate_public_token(
    form_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.rotate_public_token(db, form_id, employee)


@router.delete("/{form_id}/public-token", response_model=FormRead)
def revoke_public_token(
    form_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.revoke_public_token(db, form_id, employee)


@router.post("/{form_id}/prefill-links", response_model=PrefillLinkRead, status_code=status.HTTP_201_CREATED)
def create_prefill_link(
    form_id: int,
    payload: PrefillLinkCreate,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """A signed prefilled link (T2.2.7) for the form's public link or its
    employee page: add ?prefill=<token> to it."""
    return controller.create_prefill_link(db, form_id, payload, employee)


@router.delete("/{form_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_form(
    form_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    controller.delete_form(db, form_id, employee)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- versions (E1.5) ---------------------------------------------------------


@router.post("/{form_id}/publish", response_model=FormRead)
def publish_form(
    form_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """Publishes the draft as the next version (409 nothing_to_publish when
    it matches the current one). Activating a form publishes it too."""
    return controller.publish_form(db, form_id, employee)


@router.get("/{form_id}/versions", response_model=list[FormVersionSummary])
def list_versions(
    form_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.list_versions(db, form_id, employee)


@router.get("/{form_id}/versions/{number}", response_model=FormVersionRead)
def get_version(
    form_id: int,
    number: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.get_version(db, form_id, number, employee)


@router.get("/{form_id}/versions/{number}/diff", response_model=FormVersionDiff)
def diff_version(
    form_id: int,
    number: int,
    against: Optional[str] = Query(default=None, description='a version number, or "draft"; default: the previous version'),
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.diff_version(db, form_id, number, against, employee)


@router.post("/{form_id}/versions/{number}/restore", response_model=FormRead)
def restore_version(
    form_id: int,
    number: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """Makes the draft match this version; publish to make it live again."""
    return controller.restore_version(db, form_id, number, employee)


@router.post("/{form_id}/dry-run", response_model=DryRunRead)
@require_permission("forms:read")
def dry_run_form(
    form_id: int,
    payload: DryRunRequest,
    request: Request,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """Tries the form with these answers (T2.10.26): the path, the questions
    shown, the score and the ending a submit would give, and what it would
    refuse. Nothing is saved. Only those who may see the answer key."""
    enforce(f"form-dry-run:{employee.id}", FormsEnv.DRY_RUNS_PER_MINUTE, 60)
    return controller.dry_run(db, form_id, payload, employee, i18n.request_locale(request))


@router.get("/{form_id}/logic-check", response_model=LogicCheckRead)
@require_permission("forms:read")
def logic_check_form(
    form_id: int,
    version: Literal["published", "draft"] = Query(default="draft"),
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """Dead ends in the form's logic (T2.11.12): sections no route reaches,
    routes that never hold, questions never shown. Warnings only."""
    enforce(f"form-logic-check:{employee.id}", FormsEnv.DRY_RUNS_PER_MINUTE, 60)
    return controller.logic_check(db, form_id, employee, version)


@router.post("/{form_id}/regrade", response_model=FormRegradeRead, status_code=status.HTTP_202_ACCEPTED)
def regrade_form(
    form_id: int,
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    """Gives every older version the published version's answer key and
    regrades every finished response in the worker (T2.4.7). Those who may
    manage the form (its creator, or forms:update), like publishing."""
    return controller.regrade_form(db, form_id, employee)
