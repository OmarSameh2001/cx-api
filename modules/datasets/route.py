from fastapi import APIRouter, Depends, File, Form, UploadFile, status
from sqlalchemy.orm import Session

from common.decorator.permission import require_permission
from common.rate_limit import enforce
from config import DatasetsEnv
from db import get_db
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee
from modules.imports.route import read_upload

from . import controller
from .dto import (
    DatabaseConnection, DatabaseCreate, DatasetList, DatasetRead, DatasetUpdate, Name, RecordsPath, RoleId,
    UrlConnection, UrlCreate,
)

# The organisation is always the caller's, from the token. Passwords and URLs
# are kept encrypted and never returned.
router = APIRouter(prefix="/datasets", tags=["datasets"])

REACH = ("datasets:read", "datasets:update")


def _slowly(employee: EmployeePrincipal) -> None:
    """For what parses a file or calls a server somebody typed in."""
    enforce(f"dataset-read:{employee.id}", DatasetsEnv.DATASETS_READS_PER_MINUTE, 60)


@router.get("", response_model=DatasetList)
@require_permission(*REACH, mode="any")
def list_datasets(db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee)):
    """Those the caller may chart."""
    return controller.list_datasets(db, employee)


@router.post("/file", response_model=DatasetRead, status_code=status.HTTP_201_CREATED)
@require_permission("datasets:update")
def create_from_file(
    name: Name = Form(), role_ids: list[RoleId] = Form(default=[], max_length=100),
    records_path: RecordsPath = Form(default=""), file: UploadFile = File(),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """An .xlsx, .csv or .json file."""
    _slowly(employee)
    return controller.create_from_file(
        db, employee, name=name, role_ids=role_ids, file_name=file.filename or "", data=read_upload(file),
        records_path=records_path,
    )


@router.post("/url", response_model=DatasetRead, status_code=status.HTTP_201_CREATED)
@require_permission("datasets:update")
def create_from_url(
    payload: UrlCreate, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """JSON at an https address, which must be public."""
    _slowly(employee)
    return controller.create_from_url(db, payload, employee)


@router.post("/database", response_model=DatasetRead, status_code=status.HTTP_201_CREATED)
@require_permission("datasets:update")
def create_from_database(
    payload: DatabaseCreate, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """One table or view of a Postgres or MySQL database. The user must be one who can only read."""
    _slowly(employee)
    return controller.create_from_database(db, payload, employee)


@router.get("/{dataset_id}", response_model=DatasetRead)
@require_permission(*REACH, mode="any")
def get_dataset(
    dataset_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.get_dataset(db, dataset_id, employee)


@router.patch("/{dataset_id}", response_model=DatasetRead)
@require_permission("datasets:update")
def update_dataset(
    dataset_id: int, payload: DatasetUpdate,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    return controller.update_dataset(db, dataset_id, payload, employee)


@router.put("/{dataset_id}/file", response_model=DatasetRead)
@require_permission("datasets:update")
def replace_file(
    dataset_id: int, file: UploadFile = File(),
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    _slowly(employee)
    return controller.replace_file(db, dataset_id, employee, file_name=file.filename or "", data=read_upload(file))


@router.put("/{dataset_id}/url", response_model=DatasetRead)
@require_permission("datasets:update")
def change_url(
    dataset_id: int, payload: UrlConnection,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    _slowly(employee)
    return controller.change_url(db, dataset_id, payload, employee)


@router.put("/{dataset_id}/database", response_model=DatasetRead)
@require_permission("datasets:update")
def change_database(
    dataset_id: int, payload: DatabaseConnection,
    db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    _slowly(employee)
    return controller.change_database(db, dataset_id, payload, employee)


@router.post("/{dataset_id}/refresh", response_model=DatasetRead)
@require_permission("datasets:update")
def refresh(
    dataset_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    """Reads the URL, or the database's columns, again."""
    _slowly(employee)
    return controller.refresh(db, dataset_id, employee)


@router.delete("/{dataset_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_permission("datasets:delete")
def delete_dataset(
    dataset_id: int, db: Session = Depends(get_db), employee: EmployeePrincipal = Depends(current_employee),
):
    controller.delete_dataset(db, dataset_id, employee)
