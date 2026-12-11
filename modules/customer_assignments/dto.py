from datetime import datetime
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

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


MAX_INVITATIONS_PER_CALL = 500


class InvitationsCreate(BaseModel):
    """Emails assigned customers their personal links (T2.6.2)."""
    model_config = ConfigDict(extra="forbid")
    # None: everyone assigned who hasn't answered (up to 500 per call)
    assignment_ids: Optional[list[int]] = Field(default=None, min_length=1, max_length=MAX_INVITATIONS_PER_CALL)
    # a note from the sender, above the link
    message: Optional[Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)]] = None
    # the message's language; None: the app's default
    locale: Optional[Literal["en", "ar"]] = None
    # how it is sent: by email, or by SMS or WhatsApp to the customer's phone
    # number (T2.11.18); each channel works only when the server has providers for it
    channel: Literal["email", "sms", "whatsapp"] = "email"

    @field_validator("assignment_ids")
    @classmethod
    def _unique(cls, v):
        return list(dict.fromkeys(v)) if v is not None else v

    @field_validator("message")
    @classmethod
    def _blank_is_none(cls, v):
        return v or None


class InvitationsResult(BaseModel):
    queued: int
    # picked, but left out: they answered already, or were emailed in the last day
    already_answered: int
    recently_emailed: int
    # picked, but with no usable phone number (an SMS or WhatsApp invitation)
    no_phone: int = 0
    # more are waiting than one call sends: call again
    more: bool = False


EmailStatus = Literal["queued", "sent", "failed"]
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
    # the emailed invitation (T2.6.2): its last email, and the first time the
    # customer opened their personal link
    email_status: Optional[EmailStatus] = None
    email_sent_at: Optional[datetime] = None
    email_count: int = 0
    opened_at: Optional[datetime] = None
    # add to the form's public link as ?invite=<invite_token>; None once the
    # form has no public link
    invite_token: Optional[str] = None
    public_token: Optional[str] = None


class CustomerAssignmentResult(BaseModel):
    created: int
    already_assigned: int
    items: list[CustomerAssignmentRead]
