from fastapi import APIRouter, Depends

from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee

from . import controller
from .dto import SchemaList

router = APIRouter(prefix="/schemas", tags=["schemas"])


# the formats themselves, the same for every organisation: any employee reads
# them, and nothing here comes from the database
@router.get("", response_model=SchemaList)
def list_schemas(_: EmployeePrincipal = Depends(current_employee)):
    return controller.list_schemas()
