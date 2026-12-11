from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _clean_name(v: str) -> str:
    v = v.strip()
    if not v:
        raise ValueError("a name is required")
    return v


class FieldInfo(BaseModel):
    name: str
    kind: Literal["text", "email", "number", "boolean"]
    required: bool = False
    default: Any = None


class ProviderInfo(BaseModel):
    key: str
    label: str
    fields: list[FieldInfo]


class ConnectionCreate(BaseModel):
    provider: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=120)
    url: str = Field(min_length=1, max_length=512)
    # the provider's own settings (its `fields`)
    config: dict[str, Any] = {}
    # the credential (Odoo: an API key); stored encrypted, never returned
    secret: str = Field(min_length=1, max_length=2000, repr=False)
    form_ids: Optional[list[int]] = Field(default=None, min_length=1, max_length=500)
    enabled: bool = True

    _name = field_validator("name")(_clean_name)


class ConnectionUpdate(BaseModel):
    """Only what is sent changes. `secret` left out keeps the stored one;
    changing `url` to another host needs a new `secret`."""
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    url: Optional[str] = Field(default=None, min_length=1, max_length=512)
    config: Optional[dict[str, Any]] = None
    secret: Optional[str] = Field(default=None, min_length=1, max_length=2000, repr=False)
    form_ids: Optional[list[int]] = Field(default=None, min_length=1, max_length=500)
    # sent as null to mean every form
    all_forms: Optional[bool] = None
    enabled: Optional[bool] = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: Optional[str]) -> Optional[str]:
        return None if v is None else _clean_name(v)


class LinkCounts(BaseModel):
    pending: int = 0
    sent: int = 0
    failed: int = 0
    skipped: int = 0


class ConnectionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    provider: str
    name: str
    url: str
    config: dict[str, Any]
    form_ids: Optional[list[int]] = None
    enabled: bool
    # "••••1234": the credential is never returned
    secret_masked: str
    last_check_at: Optional[datetime] = None
    last_check_ok: Optional[bool] = None
    last_check_error: Optional[str] = None
    created_at: datetime
    counts: LinkCounts = LinkCounts()


class ConnectionCheck(BaseModel):
    ok: bool
    error: Optional[str] = None
    info: dict[str, Any] = {}


class LinkRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    submission_id: int
    status: str
    attempts: int
    last_error: Optional[str] = None
    external: dict[str, Any] = {}
    created_at: datetime
    sent_at: Optional[datetime] = None
