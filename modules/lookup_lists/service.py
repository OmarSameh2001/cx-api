"""An organisation's own answer lists for picker questions (E2.10, T2.10.10).

Every list belongs to one organisation: another organisation's list is a 404,
never a 403. Changes go to the audit log.
"""

from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.errors import AppError
from modules.audit import service as audit

from . import repository
from .dto import LookupListCreate, LookupListUpdate
from .model import LookupList


def get_list(db: Session, list_id: int, organisation_id: int) -> LookupList:
    row = repository.get_list(db, list_id)
    if row is None or row.organisation_id != organisation_id:
        raise AppError(404, "lookup_lists.not_found")
    return row


def list_lists(db: Session, organisation_id: int) -> list[LookupList]:
    return repository.list_lists(db, organisation_id)


def _ensure_name_free(db: Session, organisation_id: int, name: str, keep_id: Optional[int] = None) -> None:
    found = repository.get_by_name(db, organisation_id, name)
    if found is not None and found.id != keep_id:
        raise AppError(409, "lookup_lists.name_taken", name=name)


def create_list(db: Session, payload: LookupListCreate, *, organisation_id: int, actor_id: int) -> LookupList:
    _ensure_name_free(db, organisation_id, payload.name)
    try:
        row = repository.add(db, LookupList(
            organisation_id=organisation_id, name=payload.name, created_by=actor_id,
            items=[i.model_dump(exclude_none=True) for i in payload.items],
        ))
        audit.record_created(db, row, data={"items": len(row.items)})
        db.commit()
    except IntegrityError:
        # the same name made at the same moment by another request
        db.rollback()
        raise AppError(409, "lookup_lists.name_taken", name=payload.name)
    return row


def update_list(db: Session, list_id: int, payload: LookupListUpdate, *, organisation_id: int) -> LookupList:
    row = get_list(db, list_id, organisation_id)
    before = audit.snapshot(row)
    old_items = list(row.items or [])
    if payload.name is not None and payload.name != row.name:
        _ensure_name_free(db, organisation_id, payload.name, keep_id=row.id)
        row.name = payload.name
    if payload.items is not None:
        row.items = [i.model_dump(exclude_none=True) for i in payload.items]
    _record_changes(db, row, before, old_items)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise AppError(409, "lookup_lists.name_taken", name=payload.name)
    return row


def _record_changes(db: Session, row: LookupList, before: dict, old_items: list[dict]) -> None:
    """The change log keeps a list's items as the codes added and removed,
    and which kept their code but changed their labels, not the whole list
    before and after: a list holds up to 2000 items."""
    new_items = list(row.items or [])
    if old_items == new_items:
        audit.record_changes(db, row, before)
        return
    old_codes = [i.get("code") for i in old_items]
    new_codes = [i.get("code") for i in new_items]
    changes: dict = {"items": {"added": audit.value([c for c in new_codes if c not in old_codes]),
                               "removed": audit.value([c for c in old_codes if c not in new_codes])}}
    if before.get("name") != row.name:
        changes["name"] = [before.get("name"), row.name]
    relabelled = [i.get("code") for i in new_items if i.get("code") in old_codes and i not in old_items]
    data = {"items": len(new_items), **({"relabelled": relabelled} if relabelled else {})}
    audit.record(db, "lookup_list.updated", entity=row, changes=changes, data=data)


def delete_list(db: Session, list_id: int, *, organisation_id: int) -> None:
    row = get_list(db, list_id, organisation_id)
    # its questions would offer nothing, and their answers lose their names
    using = repository.forms_using(db, organisation_id, row.id)
    if using:
        raise AppError(409, "lookup_lists.in_use", forms=", ".join(using))
    audit.record_deleted(db, row, data={"items": len(row.items or [])})
    repository.delete(db, row)
    db.commit()


def items_of(db: Session, list_id: Optional[int], organisation_id: int) -> list[dict]:
    """A list's items for a picker question; none when the list is gone or
    belongs to another organisation (the question then offers nothing)."""
    if list_id is None:
        return []
    row = repository.get_list(db, list_id)
    if row is None or row.organisation_id != organisation_id:
        return []
    return list(row.items or [])
