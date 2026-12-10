import re
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")


def normalise_hostname(value: str) -> str:
    """forms.acme.com: lower case, no scheme, path, port or trailing dot,
    international names as their xn-- form. Raises ValueError otherwise."""
    host = value.strip().lower().rstrip(".")
    if "://" in host or "/" in host or ":" in host or "@" in host:
        raise ValueError("a domain name only, like forms.example.com")
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError("not a domain name") from exc
    labels = host.split(".")
    if len(host) > 253 or len(labels) < 2 or not all(_LABEL.match(label) for label in labels):
        raise ValueError("not a domain name")
    if labels[-1].isdigit():
        raise ValueError("a domain name, not an IP address")
    return host


class CustomDomainCreate(BaseModel):
    hostname: str = Field(min_length=3, max_length=253)

    @field_validator("hostname")
    @classmethod
    def _host(cls, v: str) -> str:
        return normalise_hostname(v)


class DnsRecord(BaseModel):
    type: str
    name: str
    value: str


class CustomDomainRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    hostname: str
    status: Literal["pending", "verified"]
    records: list[DnsRecord] = []
    created_at: datetime
    checked_at: Optional[datetime] = None
    verified_at: Optional[datetime] = None
