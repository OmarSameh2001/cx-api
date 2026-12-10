from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from modules.public_api.dto import PublicForm, PublicSubmitRequest
from modules.submissions.dto import EndingRead


class KioskCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    form_id: int = Field(gt=0, lt=2**31)
    unit_id: int = Field(gt=0, lt=2**31)
    reset_seconds: int = Field(default=8, ge=3, le=120)
    idle_seconds: int = Field(default=90, ge=20, le=900)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("a name is required")
        return v


class KioskUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    form_id: Optional[int] = Field(default=None, gt=0, lt=2**31)
    unit_id: Optional[int] = Field(default=None, gt=0, lt=2**31)
    reset_seconds: Optional[int] = Field(default=None, ge=3, le=120)
    idle_seconds: Optional[int] = Field(default=None, ge=20, le=900)
    is_active: Optional[bool] = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        v = " ".join(v.split())
        if not v:
            raise ValueError("a name is required")
        return v


class KioskRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    form_id: int
    form_name: Optional[str] = None
    unit_id: int
    unit_name: Optional[str] = None
    reset_seconds: int
    idle_seconds: int
    is_active: bool
    paired: bool
    pairing_expires_at: Optional[datetime] = None
    paired_at: Optional[datetime] = None
    last_seen_at: Optional[datetime] = None
    created_at: datetime


class KioskPairingCode(BaseModel):
    """Shown once to the admin, typed on the tablet."""
    code: str
    expires_at: datetime


# --- the tablet's side (no login: the device token) -------------------------------


class KioskPairRequest(BaseModel):
    code: str = Field(min_length=6, max_length=16)


class KioskPaired(BaseModel):
    # kept by the tablet and sent as X-Kiosk-Token; never shown again
    device_token: str


class KioskInfo(BaseModel):
    name: str
    branch_name: str
    reset_seconds: int
    idle_seconds: int
    # the form's public link token: pickers and uploads use the public endpoints
    form_token: str


class KioskForm(BaseModel):
    kiosk: KioskInfo
    form: PublicForm


class KioskSubmitRequest(PublicSubmitRequest):
    # made on the tablet once per response, so sending it again (after a lost
    # reply, or from the offline queue) never makes a second one (T2.10.19)
    client_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    # when it was answered, by the tablet's clock: answers kept offline count
    # for that moment
    answered_at: Optional[datetime] = None


class KioskSubmitResponse(BaseModel):
    submission_id: int
    # true when this client_id had already been received
    duplicate: bool = False
    # the ending the answers earned; none for a duplicate
    ending: Optional[EndingRead] = None
