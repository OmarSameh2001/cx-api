"""Excel imports (T2.5.5, T2.5.6), under the resource they fill. POST
without commit=true is the preview; with it, a file without errors is saved
whole. Importing also changes existing records, so it needs the resource's
update permission as well (checked in the service)."""
from typing import ContextManager, Optional

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy.orm import Session

from common import at_once, i18n
from common.decorator.permission import require_permission
from common.errors import AppError
from config import FilesEnv
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import MAX_FILE_BYTES, ImportResult

router = APIRouter(tags=["imports"])

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
IMPORTS_PER_MINUTE = FilesEnv.IMPORTS_PER_MINUTE


def _turn(employee: EmployeePrincipal) -> ContextManager[None]:
    """Every row of a file is looked up, with a database connection in hand."""
    return at_once.turn(employee.organisation_id, "import", rate=(f"import:{employee.id}", IMPORTS_PER_MINUTE))


def read_upload(file: UploadFile) -> bytes:
    data = file.file.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise AppError(413, "imports.too_large", max_mb=MAX_FILE_BYTES // (1024 * 1024))
    return data


def _template(kind, request: Request) -> Response:
    content = controller.template(kind, i18n.request_locale(request))
    return Response(
        content, media_type=XLSX,
        headers={"Content-Disposition": f'attachment; filename="{kind}-template.xlsx"'},
    )


@router.get("/employees/import/template")
@require_permission("employees:read")
def employees_template(request: Request, employee: EmployeePrincipal = Depends(current_employee)):
    return _template("employees", request)


@router.get("/units/import/template")
@require_permission("units:read")
def units_template(request: Request, employee: EmployeePrincipal = Depends(current_employee)):
    return _template("units", request)


@router.get("/customers/import/template")
@require_permission("customers:read")
def customers_template(request: Request, employee: EmployeePrincipal = Depends(current_employee)):
    return _template("customers", request)


@router.post("/employees/import", response_model=ImportResult)
@require_permission("employees:create")
def import_employees(
    request: Request,
    file: UploadFile = File(),
    commit: bool = Form(default=False),
    # for new accounts; none: they sign in with Google or Microsoft
    password: Optional[str] = Form(default=None, max_length=128),
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    with _turn(employee):
        return controller.run(
            db, kind="employees", data=read_upload(file), actor=employee, commit=commit,
            password=password or None, locale=i18n.request_locale(request),
        )


@router.post("/units/import", response_model=ImportResult)
@require_permission("units:create")
def import_units(
    request: Request,
    file: UploadFile = File(),
    commit: bool = Form(default=False),
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    with _turn(employee):
        return controller.run(
            db, kind="units", data=read_upload(file), actor=employee, commit=commit,
            password=None, locale=i18n.request_locale(request),
        )


@router.post("/customers/import", response_model=ImportResult)
@require_permission("customers:create")
def import_customers(
    request: Request,
    file: UploadFile = File(),
    commit: bool = Form(default=False),
    db: Session = Depends(get_db),
    employee: EmployeePrincipal = Depends(current_employee),
):
    with _turn(employee):
        return controller.run(
            db, kind="customers", data=read_upload(file), actor=employee, commit=commit,
            password=None, locale=i18n.request_locale(request),
        )
