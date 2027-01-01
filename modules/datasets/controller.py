from sqlalchemy.orm import Session

from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import DatabaseConnection, DatabaseCreate, DatasetList, DatasetRead, DatasetUpdate, UrlConnection, UrlCreate


def list_datasets(db: Session, employee: EmployeePrincipal) -> DatasetList:
    return service.list_datasets(db, employee)


def get_dataset(db: Session, dataset_id: int, employee: EmployeePrincipal) -> DatasetRead:
    return service.get_dataset(db, dataset_id, employee)


def create_from_file(
    db: Session, employee: EmployeePrincipal, *, name: str, role_ids: list[int], file_name: str, data: bytes,
    records_path: str,
) -> DatasetRead:
    return service.create_from_file(
        db, employee, name=name, role_ids=role_ids, file_name=file_name, data=data, records_path=records_path,
    )


def create_from_url(db: Session, payload: UrlCreate, employee: EmployeePrincipal) -> DatasetRead:
    return service.create_from_url(db, payload, employee)


def create_from_database(db: Session, payload: DatabaseCreate, employee: EmployeePrincipal) -> DatasetRead:
    return service.create_from_database(db, payload, employee)


def update_dataset(db: Session, dataset_id: int, payload: DatasetUpdate, employee: EmployeePrincipal) -> DatasetRead:
    return service.update_dataset(db, dataset_id, payload, employee)


def replace_file(
    db: Session, dataset_id: int, employee: EmployeePrincipal, *, file_name: str, data: bytes
) -> DatasetRead:
    return service.replace_file(db, dataset_id, employee, file_name=file_name, data=data)


def refresh(db: Session, dataset_id: int, employee: EmployeePrincipal) -> DatasetRead:
    return service.refresh(db, dataset_id, employee)


def change_url(db: Session, dataset_id: int, payload: UrlConnection, employee: EmployeePrincipal) -> DatasetRead:
    return service.change_url(db, dataset_id, payload, employee)


def change_database(
    db: Session, dataset_id: int, payload: DatabaseConnection, employee: EmployeePrincipal
) -> DatasetRead:
    return service.change_database(db, dataset_id, payload, employee)


def delete_dataset(db: Session, dataset_id: int, employee: EmployeePrincipal) -> None:
    service.delete_dataset(db, dataset_id, employee)
