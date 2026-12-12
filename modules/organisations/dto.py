from datetime import date
from typing import Annotated, Any, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from modules.subscriptions.dto import PlanSummary, SubscriptionStatus

HexColor = Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]


class OrganisationBranding(BaseModel):
    """The organisation's colours on its respondent pages (T2.10.16), with
    its logo and name. A form's own theme colours win over them."""
    model_config = ConfigDict(extra="forbid")
    # buttons, selections and the progress bar
    primary_color: Optional[HexColor] = None
    background_color: Optional[HexColor] = None


class RespondentBrand(BaseModel):
    """Who a form is from, as its respondents see it."""
    name: str
    # a short-lived link to the uploaded logo, else the stored URL
    logo: Optional[str] = None
    primary_color: Optional[str] = None
    background_color: Optional[str] = None


class OrganisationCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    logo: Optional[str] = Field(default=None, max_length=512)
    industry: Optional[str] = Field(default=None, max_length=120)
    contact_info: Optional[str] = None
    subscription_end: Optional[date] = None
    subscription_plan_id: Optional[int] = None
    external_id: Optional[str] = Field(default=None, max_length=64)


class OrganisationUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    logo: Optional[str] = Field(default=None, max_length=512)
    # an uploaded org_logo file (POST /files/uploads, purpose "org_logo");
    # null removes the uploaded logo
    logo_file_id: Optional[int] = None
    industry: Optional[str] = Field(default=None, max_length=120)
    contact_info: Optional[str] = None
    subscription_end: Optional[date] = None
    subscription_plan_id: Optional[int] = None
    external_id: Optional[str] = Field(default=None, max_length=64)
    # replaces the colours; {} goes back to the app's own
    branding: Optional[OrganisationBranding] = None


class OrganisationSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    industry: Optional[str]
    subscription_end: Optional[date]
    subscription_plan_id: Optional[int]
    subscription: Optional[SubscriptionStatus] = None


class OrganisationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    external_id: Optional[str]
    name: str
    # a short-lived link to the uploaded logo, else the stored URL
    logo: Optional[str]
    logo_file_id: Optional[int] = None
    logo_thumb: Optional[str] = None
    industry: Optional[str]
    contact_info: Optional[str]
    subscription_end: Optional[date]
    subscription_plan_id: Optional[int]
    # the plan's name and benefits, and where the subscription stands
    subscription_plan: Optional[PlanSummary] = None
    subscription: Optional[SubscriptionStatus] = None
    branding: dict[str, Any] = {}

    @field_validator("branding", mode="before")
    @classmethod
    def _none_is_empty(cls, v):
        # a row made before the column (or in memory) has none
        return v or {}
