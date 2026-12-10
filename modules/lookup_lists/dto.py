from datetime import datetime
from typing import Annotated, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

MAX_ITEMS = 2000

Code = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9_.-]{1,64}$")]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class LookupItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: Code
    en: Label
    # the Arabic label; the English one stands in without it
    ar: Optional[Label] = None


def _distinct_codes(items: list[LookupItem]) -> list[LookupItem]:
    codes = [i.code for i in items]
    if len(codes) != len(set(codes)):
        raise ValueError("each item needs its own code")
    return items


class LookupListCreate(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    items: list[LookupItem] = Field(min_length=1, max_length=MAX_ITEMS)

    @field_validator("items")
    @classmethod
    def _codes(cls, v):
        return _distinct_codes(v)


class LookupListUpdate(BaseModel):
    """Changes to a list. Codes answers already use should stay: renaming one
    leaves those answers with a code the list no longer has."""
    name: Optional[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]] = None
    items: Optional[list[LookupItem]] = Field(default=None, min_length=1, max_length=MAX_ITEMS)

    @field_validator("items")
    @classmethod
    def _codes(cls, v):
        return _distinct_codes(v) if v is not None else v


class LookupListRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    items: list[LookupItem]
    created_at: datetime
    updated_at: datetime


class LookupListSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    item_count: int = 0
