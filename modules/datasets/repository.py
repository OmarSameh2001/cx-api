"""Every query is for one organisation, on top of row-level security."""

from typing import Any, Iterable, Optional, Sequence

from sqlalchemy import delete, func, insert, select
from sqlalchemy.orm import Session

from modules.roles.model import Role

from .model import Dataset, DatasetRow

BATCH = 1000


def list_datasets(db: Session, organisation_id: int) -> list[Dataset]:
    stmt = select(Dataset).where(Dataset.organisation_id == organisation_id)
    return list(db.scalars(stmt.order_by(func.lower(Dataset.name), Dataset.id)))


def get(db: Session, dataset_id: int, organisation_id: int, *, lock: bool = False) -> Optional[Dataset]:
    stmt = select(Dataset).where(Dataset.id == dataset_id, Dataset.organisation_id == organisation_id)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return db.execute(stmt).scalar_one_or_none()


def name_taken(db: Session, organisation_id: int, name: str, keep_id: Optional[int] = None) -> bool:
    stmt = select(Dataset.id).where(
        Dataset.organisation_id == organisation_id, func.lower(Dataset.name) == func.lower(name),
    )
    return any(found != keep_id for found in db.scalars(stmt))


def count(db: Session, organisation_id: int) -> int:
    return db.scalar(select(func.count()).select_from(Dataset).where(Dataset.organisation_id == organisation_id)) or 0


def roles_in_organisation(db: Session, organisation_id: int, role_ids: Iterable[int]) -> set[int]:
    return set(db.scalars(select(Role.id).where(Role.organisation_id == organisation_id, Role.id.in_(list(role_ids)))))


def replace_rows(db: Session, dataset_id: int, organisation_id: int, rows: Sequence[dict[str, Any]]) -> None:
    db.execute(delete(DatasetRow).where(
        DatasetRow.dataset_id == dataset_id, DatasetRow.organisation_id == organisation_id,
    ))
    for at in range(0, len(rows), BATCH):
        db.execute(insert(DatasetRow), [
            {"organisation_id": organisation_id, "dataset_id": dataset_id, "data": data} for data in rows[at:at + BATCH]
        ])
