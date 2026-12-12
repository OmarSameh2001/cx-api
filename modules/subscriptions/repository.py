from datetime import date
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from modules.organisations.model import Organisation

from .model import SubscriptionPlan


def get_plan(db: Session, plan_id: int) -> Optional[SubscriptionPlan]:
    return db.get(SubscriptionPlan, plan_id)


def get_plan_by_name(db: Session, name: str) -> Optional[SubscriptionPlan]:
    return db.execute(
        select(SubscriptionPlan).where(func.lower(SubscriptionPlan.name) == name.lower()).limit(1)
    ).scalar_one_or_none()


def list_plans(db: Session) -> list[SubscriptionPlan]:
    return list(db.execute(select(SubscriptionPlan).order_by(SubscriptionPlan.name, SubscriptionPlan.id)).scalars())


def count_organisations(db: Session, plan_id: int) -> int:
    return db.execute(
        select(func.count()).select_from(Organisation).where(Organisation.subscription_plan_id == plan_id)
    ).scalar_one()


def create_plan(db: Session, *, name: str, benefits: Optional[str]) -> SubscriptionPlan:
    plan = SubscriptionPlan(name=name, benefits=benefits)
    db.add(plan)
    db.flush()
    return plan


def update_plan(db: Session, plan: SubscriptionPlan, *, data: dict) -> SubscriptionPlan:
    for key, value in data.items():
        setattr(plan, key, value)
    db.flush()
    return plan


def delete_plan(db: Session, plan: SubscriptionPlan) -> None:
    db.delete(plan)
    db.flush()


def subscription_end_of(db: Session, organisation_id: int) -> Optional[date]:
    """The organisation's last day; None for no end (or no such organisation)."""
    return db.execute(
        select(Organisation.subscription_end).where(Organisation.id == organisation_id)
    ).scalar_one_or_none()
