from typing import Optional

from sqlalchemy import func, select, union
from sqlalchemy.orm import Session

from .model import LookupList


def list_lists(db: Session, organisation_id: int) -> list[LookupList]:
    return list(db.scalars(
        select(LookupList).where(LookupList.organisation_id == organisation_id).order_by(func.lower(LookupList.name))
    ))


def get_list(db: Session, list_id: int) -> Optional[LookupList]:
    return db.get(LookupList, list_id)


def ids_in_organisation(db: Session, ids: list[int], organisation_id: int) -> set[int]:
    if not ids:
        return set()
    return set(db.scalars(
        select(LookupList.id).where(LookupList.id.in_(ids), LookupList.organisation_id == organisation_id)
    ))


def get_by_name(db: Session, organisation_id: int, name: str) -> Optional[LookupList]:
    return db.scalars(
        select(LookupList).where(LookupList.organisation_id == organisation_id, func.lower(LookupList.name) == name.lower())
    ).first()


def forms_using(db: Session, organisation_id: int, list_id: int, limit: int = 5) -> list[str]:
    """Names of the organisation's forms whose draft or any published
    version has a picker question on this list."""
    from modules.forms.model import Form, FormField, FormVersion

    in_draft = (
        select(Form.name)
        .join(FormField, FormField.form_id == Form.id)
        .where(
            Form.organisation_id == organisation_id,
            FormField.type == "lookup",
            FormField.config["list_id"].as_integer() == list_id,
        )
    )
    in_versions = (
        select(Form.name)
        .join(FormVersion, FormVersion.form_id == Form.id)
        .where(
            Form.organisation_id == organisation_id,
            FormVersion.snapshot.contains({"fields": [{"type": "lookup", "config": {"list_id": list_id}}]}),
        )
    )
    names = union(in_draft, in_versions).subquery()
    return list(db.scalars(select(names.c.name).order_by(names.c.name).limit(limit)))


def add(db: Session, row: LookupList) -> LookupList:
    db.add(row)
    db.flush()
    return row


def delete(db: Session, row: LookupList) -> None:
    db.delete(row)
