from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.orm import Session

from common.decorator.platform_admin import platform_admin, platform_admin_db
from modules.auth.dto import EmployeePrincipal

from . import controller
from .dto import PlanCreate, PlanRead, PlanUpdate

# The plan catalogue is the platform's, not an organisation's: platform admins
# manage it. An organisation sees only its own plan, inside its organisation.
router = APIRouter(prefix="/subscription-plans", tags=["subscriptions"])


@router.get("", response_model=list[PlanRead])
def list_plans(db: Session = Depends(platform_admin_db), _: EmployeePrincipal = Depends(platform_admin)):
    return controller.list_plans(db)


@router.post("", response_model=PlanRead, status_code=status.HTTP_201_CREATED)
def create_plan(payload: PlanCreate, db: Session = Depends(platform_admin_db), _: EmployeePrincipal = Depends(platform_admin)):
    return controller.create_plan(db, payload)


@router.get("/{plan_id}", response_model=PlanRead)
def get_plan(plan_id: int, db: Session = Depends(platform_admin_db), _: EmployeePrincipal = Depends(platform_admin)):
    return controller.get_plan(db, plan_id)


@router.patch("/{plan_id}", response_model=PlanRead)
def update_plan(
    plan_id: int, payload: PlanUpdate, db: Session = Depends(platform_admin_db),
    _: EmployeePrincipal = Depends(platform_admin),
):
    return controller.update_plan(db, plan_id, payload)


@router.delete("/{plan_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_plan(plan_id: int, db: Session = Depends(platform_admin_db), _: EmployeePrincipal = Depends(platform_admin)):
    controller.delete_plan(db, plan_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
