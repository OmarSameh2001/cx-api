"""Subscriptions: plans (platform admins), and the checks the public pages
and background jobs make. The ended-subscription rules are in policy.py."""

from datetime import date
from typing import Optional

from sqlalchemy.orm import Session

from common.errors import AppError
from modules.audit import service as audit

from . import repository
from .dto import PlanCreate, PlanRead, PlanUpdate
from .model import SubscriptionPlan
from .policy import is_expired, status_of  # noqa: F401  -- re-exported


def organisation_is_active(db: Session, organisation_id: Optional[int]) -> bool:
    """False once the organisation's subscription has ended. Used where
    nobody is signed in (public links, kiosks) and in background jobs."""
    if organisation_id is None:
        return True
    return not is_expired(repository.subscription_end_of(db, organisation_id))


# --- plans (platform admins) -----------------------------------------------------------


def _read(db: Session, plan: SubscriptionPlan) -> PlanRead:
    return PlanRead(
        id=plan.id, name=plan.name, benefits=plan.benefits,
        organisations=repository.count_organisations(db, plan.id),
    )


def get_plan(db: Session, plan_id: int) -> SubscriptionPlan:
    plan = repository.get_plan(db, plan_id)
    if plan is None:
        raise AppError(404, "subscriptions.not_found")
    return plan


def ensure_plan_exists(db: Session, plan_id: Optional[int]) -> None:
    if plan_id is not None and repository.get_plan(db, plan_id) is None:
        raise AppError(404, "subscriptions.not_found")


def list_plans(db: Session) -> list[PlanRead]:
    return [_read(db, p) for p in repository.list_plans(db)]


def read_plan(db: Session, plan_id: int) -> PlanRead:
    return _read(db, get_plan(db, plan_id))


def _ensure_name_free(db: Session, name: str, *, except_id: Optional[int] = None) -> None:
    other = repository.get_plan_by_name(db, name)
    if other is not None and other.id != except_id:
        raise AppError(409, "subscriptions.name_taken")


def create_plan(db: Session, payload: PlanCreate) -> PlanRead:
    _ensure_name_free(db, payload.name)
    plan = repository.create_plan(db, name=payload.name, benefits=payload.benefits)
    audit.record_created(db, plan)
    db.commit()
    return _read(db, plan)


def update_plan(db: Session, plan_id: int, payload: PlanUpdate) -> PlanRead:
    plan = get_plan(db, plan_id)
    data = payload.model_dump(exclude_unset=True)
    if data.get("name") is None:
        data.pop("name", None)
    if "name" in data:
        _ensure_name_free(db, data["name"], except_id=plan_id)
    before = audit.snapshot(plan)
    repository.update_plan(db, plan, data=data)
    audit.record_changes(db, plan, before)
    db.commit()
    return _read(db, plan)


def delete_plan(db: Session, plan_id: int) -> None:
    plan = get_plan(db, plan_id)
    if repository.count_organisations(db, plan_id):
        raise AppError(409, "subscriptions.in_use")
    audit.record_deleted(db, plan)
    repository.delete_plan(db, plan)
    db.commit()
