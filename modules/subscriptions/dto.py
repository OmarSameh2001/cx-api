from datetime import date
from typing import Annotated, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


PlanName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class PlanCreate(BaseModel):
    name: PlanName
    benefits: Optional[str] = Field(default=None, max_length=5000)


class PlanUpdate(BaseModel):
    name: Optional[PlanName] = None
    benefits: Optional[str] = Field(default=None, max_length=5000)


class PlanRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    benefits: Optional[str] = None
    # how many organisations are on it (platform screens)
    organisations: int = 0


class PlanSummary(BaseModel):
    """The plan an organisation is on, as that organisation sees it."""
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    benefits: Optional[str] = None


class SubscriptionStatus(BaseModel):
    """Where an organisation stands: `end` is its last day (inclusive; None
    means no end), `expired` is true from the day after, `days_left` counts
    down to the last day (0 on it, negative once expired; None without an end)."""
    end: Optional[date] = None
    expired: bool = False
    days_left: Optional[int] = None
