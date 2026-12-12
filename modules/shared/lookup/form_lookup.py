from typing import Optional

from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from modules.forms.model import Form


class FormLookup(BaseModel):
    id: int
    name: str


def search_forms(
    db: Session,
    *,
    organisation_id: int,
    allowed_unit_ids: Optional[list[int]],
    search: Optional[str] = None,
    limit: int = 20,
) -> list[FormLookup]:
    """Open forms of the organisation; with `allowed_unit_ids`, only those
    for everyone or for one of these units (none: for everyone only)."""
    stmt = select(Form).where(
        Form.organisation_id == organisation_id,
        Form.is_active.is_(True),
        Form.is_archived.is_(False),
    )
    if allowed_unit_ids is not None:
        untargeted = or_(
            Form.assigned_to_units.is_(None), func.coalesce(func.cardinality(Form.assigned_to_units), 0) == 0,
        )
        stmt = stmt.where(
            or_(untargeted, Form.assigned_to_units.overlap(allowed_unit_ids)) if allowed_unit_ids else untargeted
        )
    if search:
        stmt = stmt.where(Form.name.ilike(f"%{search}%"))
    rows = db.execute(stmt.limit(limit)).scalars().all()
    return [FormLookup(id=r.id, name=r.name) for r in rows]
