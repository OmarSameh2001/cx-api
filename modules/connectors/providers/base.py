"""What a connector provider is (T2.10.20).

A provider is one file in this folder that defines a class with these
members and registers an instance (see __init__.py and odoo.py). The service
knows nothing about any provider: it checks a connection's config with
`config_model`, and calls `test` and `push_response`.
"""

from dataclasses import dataclass, field
from typing import Any, ClassVar, Optional, Protocol

from pydantic import BaseModel


class ProviderError(Exception):
    """A call to the outside system failed. `code` is a short machine-readable
    reason (stored, and shown in the app); `retryable` says whether trying
    again later can help (no for a refused login, yes for a timeout)."""

    def __init__(self, code: str, *, retryable: bool):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True)
class ConnectionInfo:
    """What a provider needs to call the outside system. `secret` is the
    decrypted credential: keep it in memory only."""
    id: int
    base_url: str
    config: BaseModel
    secret: str = field(repr=False)


@dataclass(frozen=True)
class ResponseSummary:
    """A finished response, reduced to what an outside system should get:
    who (if known), which form, the score, and a link back. Never the answers."""
    submission_id: int
    form_name: str
    submitted_at: Optional[str]
    score: Optional[float]  # 0-100
    first_name: Optional[str]
    last_name: Optional[str]
    email: Optional[str]
    phone: Optional[str]
    link: str


@dataclass(frozen=True)
class FieldSpec:
    """One setting of a provider, for the screen that edits a connection."""
    name: str
    kind: str  # "text" | "email" | "number" | "boolean"
    required: bool = False
    default: Any = None


@dataclass
class CheckResult:
    ok: bool
    info: dict = field(default_factory=dict)


class Provider(Protocol):
    key: ClassVar[str]
    label: ClassVar[str]
    config_model: ClassVar[type[BaseModel]]
    fields: ClassVar[tuple[FieldSpec, ...]]

    def test(self, connection: ConnectionInfo) -> CheckResult:
        """Signs in. Raises ProviderError when it can't."""

    def push_response(self, connection: ConnectionInfo, response: ResponseSummary, external: dict) -> None:
        """Sends one response. `external` holds what an earlier try already
        made ({"partner_id": ...}); fill it in as each step succeeds, and
        skip the steps already in it, so a retry never repeats a step. Raises
        ProviderError."""
