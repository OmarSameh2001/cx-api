"""E2.10, T2.10.17: an organisation's own domains for its respondent pages.
Its admin adds one (it goes on Vercel) and is shown the DNS records to add;
checked again, it is verified. On a verified domain only that organisation's
forms open, and the public API answers that domain's pages without cookies.
Another organisation's domain is a 404."""

from datetime import datetime, timezone

import pytest

from common.services import domains as provider
from modules.audit.model import AuditEvent
from modules.custom_domains import repository as domains_repo
from modules.custom_domains import service as domains_service
from modules.custom_domains.dto import normalise_hostname
from modules.custom_domains.model import CustomDomain
from tests.conftest import REAL_PUBLIC_ORIGIN, employee_token
from tests.test_form_settings_e22 import stub_public  # noqa: F401  (fixture)

ADMIN = employee_token(id=1, organisation_id=10, is_admin=True)
MEMBER = employee_token(id=2, organisation_id=10, permissions=["forms:read", "forms:create"])
OTHER_ADMIN = employee_token(id=1, organisation_id=99, is_admin=True)
AT = datetime(2026, 12, 10, tzinfo=timezone.utc)
CNAME = {"type": "CNAME", "name": "forms", "value": "cname.vercel-dns.com"}


@pytest.fixture
def domains(monkeypatch):
    rows: dict[int, CustomDomain] = {}
    calls = []

    def add(db, row):
        row.id = 100 + len(rows)
        row.created_at = AT
        rows[row.id] = row
        return row

    monkeypatch.setattr(domains_repo, "list_domains", lambda db, org: [r for r in rows.values() if r.organisation_id == org])
    monkeypatch.setattr(domains_repo, "count_domains", lambda db, org: sum(r.organisation_id == org for r in rows.values()))
    monkeypatch.setattr(domains_repo, "get_domain", lambda db, did: rows.get(did))
    monkeypatch.setattr(domains_repo, "get_by_hostname", lambda db, h: next((r for r in rows.values() if r.hostname == h), None))
    monkeypatch.setattr(domains_repo, "verified_hosts", lambda db: {r.hostname: r.organisation_id for r in rows.values() if r.status == "verified"})
    monkeypatch.setattr(domains_repo, "add", add)
    monkeypatch.setattr(domains_repo, "delete", lambda db, row: rows.pop(row.id))
    # Vercel: the domain waits for its CNAME until told otherwise
    state = {"verified": False}
    monkeypatch.setattr(provider, "enabled", lambda: True)
    monkeypatch.setattr(provider, "add", lambda h: calls.append(("add", h)) or provider.DomainState(False, [CNAME]))
    monkeypatch.setattr(provider, "check", lambda h: calls.append(("check", h)) or (
        provider.DomainState(True, []) if state["verified"] else provider.DomainState(False, [CNAME])))
    monkeypatch.setattr(provider, "remove", lambda h: calls.append(("remove", h)))
    domains_service.forget_hosts()
    yield rows, calls, state
    domains_service.forget_hosts()


@pytest.mark.parametrize("given, kept", [
    ("Forms.Acme.com", "forms.acme.com"), ("forms.acme.com.", "forms.acme.com"),
    # an Arabic name, as DNS keeps it
    ("استبيان.مثال.مصر", "xn--mgbach8b7g0a.xn--mgbh0fb.xn--wgbh1c"),
])
def test_a_domain_name_is_kept_in_one_form(given, kept):
    assert normalise_hostname(given) == kept


@pytest.mark.parametrize("bad", ["https://forms.acme.com", "forms.acme.com/x", "forms.acme.com:8080", "acme",
                                 "-bad-.acme.com", "10.0.0.1", "a@b.com"])
def test_anything_but_a_domain_name_is_refused(client, domains, bad):
    assert client.post("/custom-domains", headers=ADMIN, json={"hostname": bad}).status_code == 422


def test_the_admin_adds_a_domain_and_it_is_verified_once_its_dns_is_in(client, db, domains):
    rows, calls, state = domains
    res = client.post("/custom-domains", headers=ADMIN, json={"hostname": "Forms.Acme.com"})
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["hostname"] == "forms.acme.com" and body["status"] == "pending"
    assert body["records"] == [CNAME]
    assert calls == [("add", "forms.acme.com")]
    assert [e.action for e in db.added if isinstance(e, AuditEvent)] == ["custom_domain.added"]

    # not yet: still pending
    assert client.post(f"/custom-domains/{body['id']}/check", headers=ADMIN).json()["status"] == "pending"
    state["verified"] = True
    res = client.post(f"/custom-domains/{body['id']}/check", headers=ADMIN)
    assert res.json()["status"] == "verified" and res.json()["records"] == [] and res.json()["verified_at"]
    assert [e.action for e in db.added if isinstance(e, AuditEvent)][-1] == "custom_domain.status_changed"

    # everyone in the organisation sees it; only the admin changes it
    assert [d["hostname"] for d in client.get("/custom-domains", headers=MEMBER).json()] == ["forms.acme.com"]
    assert client.post(f"/custom-domains/{body['id']}/check", headers=MEMBER).status_code == 403
    assert client.delete(f"/custom-domains/{body['id']}", headers=MEMBER).status_code == 403
    assert client.delete(f"/custom-domains/{body['id']}", headers=ADMIN).status_code == 204
    assert rows == {} and calls[-1] == ("remove", "forms.acme.com")


def test_only_the_admin_adds_one(client, domains):
    assert client.post("/custom-domains", headers=MEMBER, json={"hostname": "forms.acme.com"}).status_code == 403


def test_another_organisations_domain_is_not_found(client, domains):
    rows, _, _ = domains
    client.post("/custom-domains", headers=ADMIN, json={"hostname": "forms.acme.com"})
    (domain_id,) = rows
    assert client.get("/custom-domains", headers=OTHER_ADMIN).json() == []
    assert client.post(f"/custom-domains/{domain_id}/check", headers=OTHER_ADMIN).status_code == 404
    assert client.delete(f"/custom-domains/{domain_id}", headers=OTHER_ADMIN).status_code == 404
    assert domain_id in rows
    # nor can it take the same domain
    res = client.post("/custom-domains", headers=OTHER_ADMIN, json={"hostname": "forms.acme.com"})
    assert res.status_code == 409 and res.json()["error"] == "custom_domains.taken"


def test_the_apps_own_domains_and_vercels_are_refused(client, domains):
    for host in ("localhost.localhost", "cx-front-azure.vercel.app", "anything.vercel.app"):
        res = client.post("/custom-domains", headers=ADMIN, json={"hostname": host})
        assert res.status_code == 422, host


def test_a_domain_vercel_already_has_elsewhere_is_taken(client, domains, monkeypatch):
    def taken(h):
        raise provider.DomainTaken(h)

    monkeypatch.setattr(provider, "add", taken)
    res = client.post("/custom-domains", headers=ADMIN, json={"hostname": "forms.acme.com"})
    assert res.status_code == 409 and domains[0] == {}


def test_without_vercel_set_up_domains_are_unavailable(client, domains, monkeypatch):
    monkeypatch.setattr(provider, "enabled", lambda: False)
    res = client.post("/custom-domains", headers=ADMIN, json={"hostname": "forms.acme.com"})
    assert res.status_code == 503 and res.json()["error"] == "custom_domains.unavailable"


def test_an_organisation_has_a_few_at_most(client, domains, monkeypatch):
    from config import DomainsEnv

    monkeypatch.setattr(DomainsEnv, "MAX_DOMAINS_PER_ORGANISATION", 1)
    assert client.post("/custom-domains", headers=ADMIN, json={"hostname": "a.acme.com"}).status_code == 201
    res = client.post("/custom-domains", headers=ADMIN, json={"hostname": "b.acme.com"})
    assert res.status_code == 409 and res.json()["error"] == "custom_domains.too_many"


# ── respondent pages on the domain ─────────────────────────────────────────────

def verified(rows, host="forms.acme.com", org=10):
    rows[100] = CustomDomain(id=100, organisation_id=org, hostname=host, status="verified", records=[], created_at=AT)
    domains_service.forget_hosts()


def test_on_a_domain_only_its_organisations_forms_open(client, domains, stub_public, monkeypatch):
    from modules.forms import service as forms_service

    monkeypatch.setattr(forms_service, "media_for", lambda db, form, **kw: {})
    rows, _, _ = domains
    verified(rows)
    on_domain = {"Origin": "https://forms.acme.com"}
    assert client.get("/public/forms/tok", headers=on_domain).status_code == 200
    # a form of organisation 99 doesn't exist on organisation 10's domain...
    stub_public["form"].organisation_id = 99
    res = client.get("/public/forms/tok", headers=on_domain)
    assert res.status_code == 404 and res.json()["error"] == "forms.not_found"
    # ...even closed: nothing about it shows
    stub_public["form"].is_active = False
    assert client.get("/public/forms/tok", headers=on_domain).status_code == 404
    stub_public["form"].is_active = True
    # nor is it sent there
    assert client.post("/public/forms/tok/submit", headers=on_domain, json={"answers": {}}).status_code == 404
    # on the app's own domain, or from a domain not yet verified, it opens as before
    assert client.get("/public/forms/tok").status_code == 200
    assert client.get("/public/forms/tok", headers={"Origin": "http://localhost:3000"}).status_code == 200
    rows[100].status = "pending"
    domains_service.forget_hosts()
    assert client.get("/public/forms/tok", headers=on_domain).status_code == 200


def test_the_domains_pages_may_call_the_public_api_without_cookies(client, domains, monkeypatch):
    from common.middleware import custom_domain_cors

    rows, _, _ = domains
    verified(rows)
    monkeypatch.setattr(custom_domain_cors, "_verified_owner", lambda origin: domains_service.verified_hosts(None).get(
        domains_service.host_of(origin)))
    preflight = {"Origin": "https://forms.acme.com", "Access-Control-Request-Method": "POST",
                 "Access-Control-Request-Headers": "content-type"}
    res = client.options("/public/forms/tok/submit", headers=preflight)
    assert res.status_code == 200
    assert res.headers["access-control-allow-origin"] == "https://forms.acme.com"
    assert "access-control-allow-credentials" not in res.headers
    # only the public API
    res = client.options("/forms/7", headers=preflight)
    assert res.headers.get("access-control-allow-origin") != "https://forms.acme.com"
    # a domain not verified gets nothing
    res = client.options("/public/forms/tok/submit", headers={**preflight, "Origin": "https://evil.example.com"})
    assert res.headers.get("access-control-allow-origin") is None


def test_emailed_links_use_the_organisations_own_verified_domain(db, monkeypatch):
    # conftest stubs public_origin for other tests; the real one asks for the
    # caller's organisation's verified domains only
    real = REAL_PUBLIC_ORIGIN
    asked = []
    monkeypatch.setattr(domains_repo, "first_verified", lambda db, organisation_id: asked.append(organisation_id) or "forms.acme.io")
    assert real(db, 10) == "https://forms.acme.io"
    monkeypatch.setattr(domains_repo, "first_verified", lambda db, organisation_id: None)
    assert real(db, 11) is None
    assert asked == [10]
