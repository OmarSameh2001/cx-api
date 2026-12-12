from datetime import datetime
from typing import Optional

from common.dto import CleanModel
from pydantic import ConfigDict, EmailStr, Field, field_validator


def _blank_is_none(v):
    if isinstance(v, str):
        v = v.strip()
        return v or None
    return v


class CustomerCreate(CleanModel):
    model_config = ConfigDict(extra="forbid")
    first_name: str = Field(min_length=1, max_length=120)
    last_name: str = Field(min_length=1, max_length=120)
    # unique within the organisation, ignoring case
    email: EmailStr
    phone: Optional[str] = Field(default=None, max_length=32)
    # e.g. the CRM's id; unique within the organisation
    external_id: Optional[str] = Field(default=None, max_length=64)

    _blank = field_validator("phone", "external_id")(classmethod(lambda cls, v: _blank_is_none(v)))


class CustomerUpdate(CleanModel):
    model_config = ConfigDict(extra="forbid")
    first_name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    last_name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    email: Optional[EmailStr] = None
    phone: Optional[str] = Field(default=None, max_length=32)
    external_id: Optional[str] = Field(default=None, max_length=64)

    _blank = field_validator("phone", "external_id")(classmethod(lambda cls, v: _blank_is_none(v)))


class CustomerSummary(CleanModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    first_name: str
    last_name: str
    email: str
    phone: Optional[str] = None
    external_id: Optional[str] = None
    # finished responses (submitted or late)
    responses: int = 0
    last_response_at: Optional[datetime] = None


class CustomerRead(CustomerSummary):
    organisation_id: int
