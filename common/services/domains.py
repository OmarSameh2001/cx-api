"""Adding an organisation's own domain to cx-front on Vercel (T2.10.17).

    from common.services import domains
    domains.enabled()                 # False without VERCEL_API_TOKEN and VERCEL_PROJECT_ID
    state = domains.add("forms.acme.com")
    state = domains.check("forms.acme.com")
    domains.remove("forms.acme.com")

A state says whether the domain serves cx-front yet and the DNS records its
owner still has to add: the routing record (a CNAME for a subdomain, an A
record for an apex domain) and, when Vercel asks for one, a TXT record that
proves the domain is theirs. Vercel checks the DNS itself.
"""

from dataclasses import dataclass, field
from typing import Optional

import requests
from loguru import logger

from config import DomainsEnv as Env

API = "https://api.vercel.com"
# what Vercel asks domains to point at
CNAME_TARGET = "cname.vercel-dns.com"
APEX_ADDRESS = "76.76.21.21"


class DomainsUnavailable(Exception):
    """Vercel couldn't be reached, or refused the request for a reason of its own."""


class DomainTaken(Exception):
    """The domain is already on another Vercel project (or account)."""


@dataclass
class DomainState:
    verified: bool
    # what the owner still has to add: {"type", "name", "value"}
    records: list[dict] = field(default_factory=list)


def enabled() -> bool:
    return bool(Env.VERCEL_API_TOKEN and Env.VERCEL_PROJECT_ID)


def _params() -> dict:
    return {"teamId": Env.VERCEL_TEAM_ID} if Env.VERCEL_TEAM_ID else {}


def _call(method: str, path: str, **kwargs) -> requests.Response:
    if not enabled():
        raise DomainsUnavailable("custom domains aren't set up (VERCEL_API_TOKEN, VERCEL_PROJECT_ID)")
    try:
        return requests.request(
            method, f"{API}{path}", params=_params(), timeout=Env.VERCEL_TIMEOUT_SECONDS,
            headers={"Authorization": f"Bearer {Env.VERCEL_API_TOKEN}"}, **kwargs,
        )
    except requests.RequestException as exc:
        logger.warning("vercel {} {} failed: {!r}", method, path, exc)
        raise DomainsUnavailable(str(exc)) from exc


def _json(res: requests.Response) -> dict:
    try:
        body = res.json()
    except ValueError:
        body = {}
    return body if isinstance(body, dict) else {}


def _routing_record(hostname: str) -> dict:
    # an apex domain (acme.com) can't take a CNAME
    if hostname.count(".") == 1:
        return {"type": "A", "name": "@", "value": APEX_ADDRESS}
    return {"type": "CNAME", "name": hostname.split(".", 1)[0], "value": CNAME_TARGET}


def _state(hostname: str, project_domain: dict, misconfigured: bool) -> DomainState:
    records = []
    for v in project_domain.get("verification") or []:
        if isinstance(v, dict) and v.get("type") and v.get("value"):
            records.append({"type": str(v["type"]), "name": str(v.get("domain") or hostname), "value": str(v["value"])})
    if misconfigured:
        records.insert(0, _routing_record(hostname))
    verified = bool(project_domain.get("verified")) and not misconfigured
    return DomainState(verified=verified, records=records)


def _misconfigured(hostname: str) -> bool:
    res = _call("GET", f"/v6/domains/{hostname}/config")
    if res.status_code >= 400:
        raise DomainsUnavailable(f"config {res.status_code}")
    return bool(_json(res).get("misconfigured", True))


def add(hostname: str) -> DomainState:
    res = _call("POST", f"/v10/projects/{Env.VERCEL_PROJECT_ID}/domains", json={"name": hostname})
    body = _json(res)
    code = (body.get("error") or {}).get("code") if isinstance(body.get("error"), dict) else None
    if res.status_code == 409 and code != "domain_already_in_use_by_project":
        raise DomainTaken(hostname)
    if res.status_code >= 400 and res.status_code != 409:
        logger.warning("vercel refused domain {}: {} {}", hostname, res.status_code, code)
        raise DomainsUnavailable(f"add {res.status_code} {code}")
    return check(hostname)


def check(hostname: str) -> DomainState:
    """Asks Vercel to check the domain's DNS again, and says what is still missing."""
    res = _call("POST", f"/v9/projects/{Env.VERCEL_PROJECT_ID}/domains/{hostname}/verify")
    if res.status_code >= 400 and res.status_code not in (400, 409):
        # 400/409: not verified yet; the domain's own details say why
        raise DomainsUnavailable(f"verify {res.status_code}")
    got = _call("GET", f"/v9/projects/{Env.VERCEL_PROJECT_ID}/domains/{hostname}")
    if got.status_code >= 400:
        raise DomainsUnavailable(f"get {got.status_code}")
    return _state(hostname, _json(got), _misconfigured(hostname))


def remove(hostname: str) -> None:
    res = _call("DELETE", f"/v9/projects/{Env.VERCEL_PROJECT_ID}/domains/{hostname}")
    if res.status_code >= 400 and res.status_code != 404:
        raise DomainsUnavailable(f"remove {res.status_code}")
