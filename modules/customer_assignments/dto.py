from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_CUSTOMERS_PER_CALL = 500


class CustomerAssignmentCreate(BaseModel):
    """Customers asked to answer the form, each through a personal link (T2.5.7).
    Customers already assigned keep their assignment (and link)."""
    model_config = ConfigDict(extra="forbid")
    customer_ids: list[int] = Field(min_length=1, max_length=MAX_CUSTOMERS_PER_CALL)
    due_at: Optional[datetime] = None

    @field_validator("customer_ids")
    @classmethod
    def _unique(cls, v):
        return list(dict.fromkeys(v))

    @field_validator("due_at")
    @classmethod
    def _aware(cls, v):
        if v is not None and v.tzinfo is None:
            raise ValueError("due_at needs a time zone (e.g. 2026-12-01T09:00:00Z)")
        return v


AssignmentStatus = Literal["pending", "answered", "overdue"]


class CustomerAssignmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    form_id: int
    form_name: Optional[str] = None
    customer_id: int
    customer_name: Optional[str] = None
    customer_email: Optional[str] = None
    assigned_at: datetime
    due_at: Optional[datetime] = None
    answered_at: Optional[datetime] = None
    submission_id: Optional[int] = None
    status: AssignmentStatus = "pending"
    # add to the form's public link as ?invite=<invite_token>; None once the
    # form has no public link
    invite_token: Optional[str] = None
    public_token: Optional[str] = None


class CustomerAssignmentResult(BaseModel):
    created: int
    already_assigned: int
    items: list[CustomerAssignmentRead]
