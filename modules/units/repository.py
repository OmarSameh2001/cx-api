from typing import Iterable, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .model import Unit


def get_descendant_unit_ids(db: Session, root_unit_id: int) -> list[int]:
    """Return root_unit_id plus every transitive child unit id."""
    base = (
        select(Unit.id, Unit.parent_unit_id)
        .where(Unit.id == root_unit_id)
        .cte(name="unit_tree", recursive=True)
    )
    # UNION, not UNION ALL: a row already in the tree is not added again, so
    # the walk ends even if the units form a cycle
    tree = base.union(
        select(Unit.id, Unit.parent_unit_id).join(base, Unit.parent_unit_id == base.c.id)
    )
    rows = db.execute(select(tree.c.id)).all()
    return [row[0] for row in rows]


def descendants_in_organisation(db: Session, root_ids: list[int], organisation_id: int) -> set[int]:
    """These units of the organisation and every unit under them."""
    if not root_ids:
        return set()
    base = (
        select(Unit.id, Unit.parent_unit_id)
        .where(Unit.id.in_(root_ids), Unit.organisation_id == organisation_id)
        .cte(name="unit_trees", recursive=True)
    )
    tree = base.union(
        select(Unit.id, Unit.parent_unit_id)
        .join(base, Unit.parent_unit_id == base.c.id)
        .where(Unit.organisation_id == organisation_id)
    )
    return {row[0] for row in db.execute(select(tree.c.id)).all()}


def unit_and_above(unit_id: int, organisation_id: int):
    """The unit, the one it is under and so on up, as a query of their ids."""
    base = (
        select(Unit.id, Unit.parent_unit_id)
        .where(Unit.id == unit_id, Unit.organisation_id == organisation_id)
        .cte(name="units_above", recursive=True)
    )
    above = base.union(
        select(Unit.id, Unit.parent_unit_id)
        .join(base, Unit.id == base.c.parent_unit_id)
        .where(Unit.organisation_id == organisation_id)
    )
    return select(above.c.id)


def places_in_organisation(db: Session, unit_ids: Iterable[int], organisation_id: int) -> dict[int, tuple[float, float]]:
    """Where those of these units are that have a place: (latitude, longitude)."""
    wanted = list(unit_ids)
    if not wanted:
        return {}
    stmt = select(Unit.id, Unit.latitude, Unit.longitude).where(
        Unit.id.in_(wanted), Unit.organisation_id == organisation_id, Unit.latitude.is_not(None),
    )
    return {row.id: (row.latitude, row.longitude) for row in db.execute(stmt).all()}


def get_unit(db: Session, unit_id: int) -> Optional[Unit]:
    return db.get(Unit, unit_id)


def unit_ids_in_organisation(db: Session, unit_ids: list[int], organisation_id: int) -> set[int]:
    """Which of these unit ids exist in the organisation, in one query."""
    if not unit_ids:
        return set()
    stmt = select(Unit.id).where(Unit.id.in_(unit_ids), Unit.organisation_id == organisation_id)
    return set(db.execute(stmt).scalars().all())


def names_in_organisation(
    db: Session, unit_ids: Iterable[int], organisation_id: int, *, within: Optional[list[int]] = None
) -> dict[int, str]:
    """The names of those among these units that the organisation has; with
    `within`, only of those that are one of these too."""
    wanted = list(unit_ids)
    if not wanted or within == []:
        return {}
    stmt = select(Unit.id, Unit.name).where(Unit.id.in_(wanted), Unit.organisation_id == organisation_id)
    if within is not None:
        stmt = stmt.where(Unit.id.in_(within))
    return {row.id: row.name for row in db.execute(stmt).all()}


def get_unit_by_external_id(db: Session, external_id: str, organisation_id: int) -> Optional[Unit]:
    """External ids are unique per organisation, so only its own are looked at."""
    return db.execute(
        select(Unit).where(Unit.external_id == external_id, Unit.organisation_id == organisation_id)
    ).scalar_one_or_none()


def units_by_external_ids(db: Session, *, organisation_id: int, external_ids: list[str]) -> dict[str, Unit]:
    """The organisation's units with these external ids, by external id."""
    if not external_ids:
        return {}
    rows = db.execute(
        select(Unit).where(Unit.organisation_id == organisation_id, Unit.external_id.in_(external_ids))
    ).scalars().all()
    return {u.external_id: u for u in rows}


def all_units(db: Session, *, organisation_id: int) -> list[Unit]:
    """Every unit of the organisation (imports check parents against them)."""
    return list(db.execute(select(Unit).where(Unit.organisation_id == organisation_id)).scalars().all())


def list_units(
    db: Session,
    *,
    organisation_id: int,
    type: Optional[str] = None,
    limit: int = 200,
    offset: int = 0,
) -> list[Unit]:
    stmt = select(Unit).where(Unit.organisation_id == organisation_id)
    if type is not None:
        stmt = stmt.where(Unit.type == type)
    stmt = (
        stmt
        .order_by(Unit.name, Unit.id)
        .limit(limit)
        .offset(offset)
    )
    return list(db.execute(stmt).scalars().all())


def active_branches(
    db: Session,
    *,
    organisation_id: int,
    search: str = "",
    ids: Optional[list[int]] = None,
    limit: int = 50,
) -> list[Unit]:
    """One organisation's active branches by name: those whose name contains
    `search` (any case), or those of `ids`. For picker questions (T2.10.10)."""
    stmt = select(Unit).where(
        Unit.organisation_id == organisation_id,
        Unit.type == "branch",
        Unit.is_active.is_(True),
    )
    if ids is not None:
        stmt = stmt.where(Unit.id.in_(ids))
    elif search:
        escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        stmt = stmt.where(Unit.name.ilike(f"%{escaped}%", escape="\\"))
    return list(db.execute(stmt.order_by(Unit.name, Unit.id).limit(limit)).scalars().all())


def count_units(db: Session, *, organisation_id: int, type: Optional[str] = None) -> int:
    stmt = select(func.count()).select_from(Unit).where(Unit.organisation_id == organisation_id)
    if type is not None:
        stmt = stmt.where(Unit.type == type)
    return db.execute(stmt).scalar_one()


def create_unit(
    db: Session,
    *,
    name: str,
    organisation_id: int,
    type: Optional[str] = None,
    contact_info: Optional[str] = None,
    is_active: bool = True,
    parent_unit_id: Optional[int] = None,
    external_id: Optional[str] = None,
    head_employee_id: Optional[int] = None,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
) -> Unit:
    unit = Unit(
        name=name,
        type=type,
        contact_info=contact_info,
        is_active=is_active,
        organisation_id=organisation_id,
        parent_unit_id=parent_unit_id,
        external_id=external_id,
        head_employee_id=head_employee_id,
        latitude=latitude,
        longitude=longitude,
    )
    db.add(unit)
    db.flush()
    return unit


def update_unit(db: Session, unit: Unit, *, data: dict) -> Unit:
    for key, value in data.items():
        setattr(unit, key, value)
    db.flush()
    return unit


def delete_unit(db: Session, unit: Unit) -> None:
    db.delete(unit)
