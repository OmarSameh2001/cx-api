from sqlalchemy.orm import Session

from . import service
from .dto import PlanCreate, PlanRead, PlanUpdate


def list_plans(db: Session) -> list[PlanRead]:
    return service.list_plans(db)


def get_plan(db: Session, plan_id: int) -> PlanRead:
    return service.read_plan(db, plan_id)


def create_plan(db: Session, payload: PlanCreate) -> PlanRead:
    return service.create_plan(db, payload)


def update_plan(db: Session, plan_id: int, payload: PlanUpdate) -> PlanRead:
    return service.update_plan(db, plan_id, payload)


def delete_plan(db: Session, plan_id: int) -> None:
    service.delete_plan(db, plan_id)
