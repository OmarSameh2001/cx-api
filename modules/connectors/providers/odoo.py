"""Odoo over JSON-RPC (T2.10.20).

Talks to <url>/jsonrpc: the "common" service to sign in (the API key goes where
the password does) and the "object" service's execute_kw for everything else.
For a finished response it
  1. finds the customer's contact (res.partner) by email, then by phone, and
     creates one when none exists (create_contacts);
  2. posts a note on that contact (message_post, an internal note, not an email);
  3. when the score is below lead_below_score, creates a lead (crm.lead) for
     them. Without the CRM app installed it does 1 and 2 and leaves the lead.
Each step is remembered in `external`, so a retry never repeats one.
"""

from typing import Any, ClassVar, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from common.services import safe_http

from . import register
from .base import CheckResult, ConnectionInfo, FieldSpec, ProviderError, ResponseSummary


class OdooConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    database: str = Field(min_length=1, max_length=63)
    login: str = Field(min_length=1, max_length=255)
    create_contacts: bool = True
    # a response scoring below this (0-100) also opens a lead; None = never
    lead_below_score: Optional[float] = Field(default=None, ge=0, le=100)

    @field_validator("database", "login")
    @classmethod
    def _trim(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("required")
        return v


def _jsonrpc_url(base_url: str) -> str:
    return base_url.rstrip("/").removesuffix("/jsonrpc") + "/jsonrpc"


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class _Rpc:
    """One signed-in conversation with Odoo."""

    def __init__(self, connection: ConnectionInfo):
        self.url = _jsonrpc_url(connection.base_url)
        self.config: OdooConfig = connection.config  # type: ignore[assignment]
        self.secret = connection.secret
        self.uid: Optional[int] = None
        self._calls = 0

    def _call(self, service: str, method: str, *args: Any) -> Any:
        self._calls += 1
        body = {"jsonrpc": "2.0", "method": "call", "params": {"service": service, "method": method, "args": list(args)},
                "id": self._calls}
        try:
            reply = call_jsonrpc(self.url, body)
        except safe_http.UnsafeUrl as exc:
            raise ProviderError(f"url_{exc.code}", retryable=exc.retryable)
        except safe_http.HttpFailure as exc:
            if exc.status in (401, 403):
                raise ProviderError("auth_failed", retryable=False)
            raise ProviderError(exc.code, retryable=exc.retryable)
        if not isinstance(reply, dict):
            raise ProviderError("bad_reply", retryable=False)
        error = reply.get("error")
        if error:
            data = error.get("data") or {}
            name, message = str(data.get("name") or ""), str(data.get("message") or "")
            if name.endswith("KeyError") or (message.startswith("Object ") and "exist" in message):
                # the model isn't there, e.g. the CRM app isn't installed
                raise ProviderError("odoo_model_missing", retryable=False)
            if "AccessDenied" in name or "AccessError" in name:
                raise ProviderError("access_denied", retryable=False)
            if "UserError" in name or "ValidationError" in name or "MissingError" in name:
                raise ProviderError("odoo_refused", retryable=False)
            raise ProviderError("odoo_error", retryable=True)
        return reply.get("result")

    def login(self) -> int:
        uid = self._call("common", "authenticate", self.config.database, self.config.login, self.secret, {})
        if not uid or isinstance(uid, bool):
            raise ProviderError("auth_failed", retryable=False)
        self.uid = int(uid)
        return self.uid

    def execute(self, model: str, method: str, args: list, kwargs: Optional[dict] = None) -> Any:
        if self.uid is None:
            self.login()
        return self._call("object", "execute_kw", self.config.database, self.uid, self.secret, model, method,
                          args, kwargs or {})

    def version(self) -> dict:
        return self._call("common", "version") or {}

    def has_model(self, model: str) -> bool:
        try:
            self.execute(model, "fields_get", [["id"]], {"attributes": ["type"]})
        except ProviderError as exc:
            if exc.code == "odoo_model_missing":
                return False
            raise
        return True


def call_jsonrpc(url: str, body: dict) -> Any:
    """The one place Odoo is called over the network; tests replace it."""
    return safe_http.post_json(url, body)


def _full_name(response: ResponseSummary) -> str:
    name = " ".join(p for p in (response.first_name, response.last_name) if p).strip()
    return name or response.email or response.phone or "-"


def _score_text(response: ResponseSummary) -> str:
    return "" if response.score is None else f"{response.score:g}%"


def _note(response: ResponseSummary) -> str:
    # plain text: Odoo escapes a body sent over RPC and wraps it in a paragraph
    score = f" Score: {_score_text(response)}." if response.score is not None else ""
    return f"Response to \"{response.form_name}\" received in CX.{score} {response.link}"


def _id_of(result: Any) -> int:
    """message_post answers with a list of ids over RPC (an id in older versions)."""
    if isinstance(result, list):
        result = result[0] if result else 0
    return int(result) if isinstance(result, int) else 0


class OdooProvider:
    key: ClassVar[str] = "odoo"
    label: ClassVar[str] = "Odoo"
    config_model: ClassVar[type[BaseModel]] = OdooConfig
    fields: ClassVar[tuple[FieldSpec, ...]] = (
        FieldSpec("database", "text", required=True),
        FieldSpec("login", "email", required=True),
        FieldSpec("create_contacts", "boolean", default=True),
        FieldSpec("lead_below_score", "number"),
    )

    def test(self, connection: ConnectionInfo) -> CheckResult:
        rpc = _Rpc(connection)
        version = rpc.version().get("server_version")
        rpc.login()
        return CheckResult(ok=True, info={"server_version": version, "leads": rpc.has_model("crm.lead")})

    def _find_partner(self, rpc: _Rpc, response: ResponseSummary) -> Optional[int]:
        if response.email:
            found = rpc.execute("res.partner", "search", [[["email", "=ilike", _escape_like(response.email.strip())]]],
                                {"limit": 1, "order": "id"})
            if found:
                return int(found[0])
        if response.phone:
            found = rpc.execute("res.partner", "search", [[["phone", "=", response.phone.strip()]]],
                                {"limit": 1, "order": "id"})
            if found:
                return int(found[0])
        return None

    def push_response(self, connection: ConnectionInfo, response: ResponseSummary, external: dict) -> None:
        config: OdooConfig = connection.config  # type: ignore[assignment]
        rpc = _Rpc(connection)
        rpc.login()

        if "partner_id" not in external and (response.email or response.phone):
            partner = self._find_partner(rpc, response)
            if partner is None and config.create_contacts:
                values = {"name": _full_name(response)}
                if response.email:
                    values["email"] = response.email.strip()
                if response.phone:
                    values["phone"] = response.phone.strip()
                partner = int(rpc.execute("res.partner", "create", [values]))
                external["partner_created"] = True
            if partner is not None:
                external["partner_id"] = partner

        if "partner_id" in external and "note_id" not in external:
            note = rpc.execute(
                "res.partner", "message_post", [[external["partner_id"]]],
                {"body": _note(response), "message_type": "comment", "subtype_xmlid": "mail.mt_note"},
            )
            external["note_id"] = _id_of(note)

        low = config.lead_below_score is not None and response.score is not None \
            and response.score < config.lead_below_score
        if low and "lead_id" not in external and "lead_skipped" not in external:
            if not rpc.has_model("crm.lead"):
                external["lead_skipped"] = "crm_missing"
            else:
                values: dict[str, Any] = {
                    "name": f"Low score: {response.form_name} ({_score_text(response)})"[:250],
                    "description": f"Response {response.submission_id} scored {_score_text(response)}, below "
                                   f"{config.lead_below_score:g}%.\n{response.link}",
                    "type": "lead",
                }
                if "partner_id" in external:
                    values["partner_id"] = external["partner_id"]
                if response.email:
                    values["email_from"] = response.email.strip()
                if response.phone:
                    values["phone"] = response.phone.strip()
                if "partner_id" not in external:
                    values["contact_name"] = _full_name(response)
                external["lead_id"] = int(rpc.execute("crm.lead", "create", [values]))

        if not external.get("partner_id") and not external.get("lead_id") and not external.get("lead_skipped"):
            external["nothing_to_send"] = True


register(OdooProvider())
