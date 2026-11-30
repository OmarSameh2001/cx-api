from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

# What a unit can be. A branch is a unit of type "branch" (T2.5.2): the place
# customers rate and results are counted under.
UNIT_TYPES = ("company", "department", "team", "branch")


def _known_type(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    v = v.strip().lower()
    if not v:
        return None
    if v not in UNIT_TYPES:
        raise ValueError(f"type must be one of {', '.join(UNIT_TYPES)}")
    return v


class UnitCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    type: Optional[str] = Field(default=None, max_length=64)
    contact_info: Optional[str] = None
    is_active: bool = True
    organisation_id: int
    parent_unit_id: Optional[int] = None
    external_id: Optional[str] = Field(default=None, max_length=64)
    # an employee of the same organisation
    head_employee_id: Optional[int] = None

    _type = field_validator("type")(classmethod(lambda cls, v: _known_type(v)))


class UnitUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    type: Optional[str] = Field(default=None, max_length=64)
    contact_info: Optional[str] = None
    is_active: Optional[bool] = None
    parent_unit_id: Optional[int] = None
    external_id: Optional[str] = Field(default=None, max_length=64)
    head_employee_id: Optional[int] = None

    _type = field_validator("type")(classmethod(lambda cls, v: _known_type(v)))


class UnitSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    type: Optional[str]
    is_active: bool
    organisation_id: int
    parent_unit_id: Optional[int]
    head_employee_id: Optional[int] = None
    head_name: Optional[str] = None


class UnitRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    external_id: Optional[str]
    name: str
    type: Optional[str]
    contact_info: Optional[str]
    is_active: bool
    organisation_id: int
    parent_unit_id: Optional[int]
    head_employee_id: Optional[int] = None
    head_name: Optional[str] = None
