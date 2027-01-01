from typing import Annotated, Literal, Optional

from pydantic import AwareDatetime, ConfigDict, Field

from common.dto import CleanModel
from modules.schemas.fields import RowId

MAX_WORKFLOWS = 50


class DelegationCreate(CleanModel):
    model_config = ConfigDict(extra="forbid")
    # whose tasks: the caller's own unless an admin names somebody
    employee_id: Optional[RowId] = None
    delegate_id: RowId
    # null or past: from now on
    starts_at: Optional[AwareDatetime] = None
    ends_at: AwareDatetime
    # null: every workflow
    workflow_ids: Optional[Annotated[list[RowId], Field(min_length=1, max_length=MAX_WORKFLOWS)]] = None


class NamedRef(CleanModel):
    """Somebody or something by name; the name is null once it's deleted."""
    id: int
    name: Optional[str] = None


class DelegationRead(CleanModel):
    id: int
    employee: NamedRef
    delegate: NamedRef
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    # set when it was ended early
    ended_at: Optional[AwareDatetime]
    status: Literal["scheduled", "active", "ended"]
    # null: every workflow
    workflows: Optional[list[NamedRef]]
    created_by: Optional[NamedRef]
    can_end: bool
