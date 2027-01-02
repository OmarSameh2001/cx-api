"""E2.10 connectors (T2.10.20): the encrypted credential, the SSRF guard, the
Odoo provider against a stand-in Odoo, the queue and delivery, and isolation
between organisations."""

import json
import socket
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from common.events.registry import handlers_for
from common.services import safe_http, secrets
from common.worker.registry import JOBS
from config import ConnectorsEnv, SecretsEnv
from modules.audit.model import AuditEvent
from modules.connectors import providers, repository, service
from modules.connectors.model import Connection, ConnectorLink
from modules.connectors.providers import odoo
from modules.connectors.providers.base import ConnectionInfo, ProviderError, ResponseSummary
from modules.submissions import repository as submissions_repo
from tests.conftest import employee_token

ALL = ["connectors:read", "connectors:create", "connectors:update", "connectors:delete"]
ADMIN = employee_token(id=1, organisation_id=10, is_admin=True, permissions=ALL)
READER = employee_token(id=2, organisation_id=10, permissions=["connectors:read"])
AGENT = employee_token(id=3, organisation_id=10, permissions=["customers:read", "forms:read"])
OTHER_ADMIN = employee_token(id=1, organisation_id=99, is_admin=True, permissions=ALL)
API_KEY = "0123456789abcdef-the-api-key"
AT = datetime(2026, 12, 11, tzinfo=timezone.utc)
PUBLIC = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setattr(SecretsEnv, "SECRETS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(ConnectorsEnv, "CONNECTORS_ALLOW_PRIVATE_URLS", False)
    monkeypatch.setattr(safe_http.socket, "getaddrinfo", lambda host, port, **kw: PUBLIC)


# --- the encrypted credential ------------------------------------------------------------


def test_a_secret_round_trips_and_is_sealed_to_its_record():
    token = secrets.encrypt(API_KEY, context="connection:10:1")
    assert API_KEY not in token
    assert secrets.decrypt(token, context="connection:10:1") == API_KEY
    with pytest.raises(secrets.SecretsInvalid):  # the same token on another organisation's row
        secrets.decrypt(token, context="connection:99:1")
    with pytest.raises(secrets.SecretsInvalid):
        secrets.decrypt("not a token", context="connection:10:1")


def test_a_key_can_be_rotated_without_losing_old_secrets(monkeypatch):
    from cryptography.fernet import Fernet

    old = SecretsEnv.SECRETS_KEY
    token = secrets.encrypt("s3cret-value-123", context="c")
    new = Fernet.generate_key().decode()
    monkeypatch.setattr(SecretsEnv, "SECRETS_KEY", f"{new},{old}")
    assert secrets.decrypt(token, context="c") == "s3cret-value-123"
    monkeypatch.setattr(SecretsEnv, "SECRETS_KEY", new)
    with pytest.raises(secrets.SecretsInvalid):
        secrets.decrypt(token, context="c")


def test_without_a_key_nothing_is_stored(monkeypatch):
    monkeypatch.setattr(SecretsEnv, "SECRETS_KEY", "")
    assert not secrets.enabled()
    with pytest.raises(secrets.SecretsUnavailable):
        secrets.encrypt("x", context="c")
    monkeypatch.setattr(SecretsEnv, "SECRETS_KEY", "garbage")
    assert not secrets.enabled()


def test_masking_shows_at_most_the_last_four():
    assert secrets.hint(API_KEY) == "-key" and secrets.mask(secrets.hint(API_KEY)) == "••••-key"
    assert secrets.mask(secrets.hint("short")) == "••••"


# --- the SSRF guard ---------------------------------------------------------------------


@pytest.mark.parametrize("url, code", [
    ("http://acme.odoo.com", "https_only"),
    ("ftp://acme.odoo.com", "invalid_url"),
    ("https://user:pw@acme.odoo.com", "credentials_in_url"),
    ("https:///path", "invalid_url"),
])
def test_urls_that_are_not_plain_https_are_refused(url, code):
    with pytest.raises(safe_http.UnsafeUrl) as exc:
        safe_http.check_url(url)
    assert exc.value.code == code


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.1.2.3", "172.16.0.9", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
    "224.0.0.1", "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1",
])
def test_private_loopback_and_link_local_addresses_are_refused(monkeypatch, address):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    monkeypatch.setattr(safe_http.socket, "getaddrinfo",
                        lambda host, port, **kw: [(family, socket.SOCK_STREAM, 6, "", (address, 443))])
    with pytest.raises(safe_http.UnsafeUrl) as exc:
        safe_http.check_url("https://evil.example.com")
    assert exc.value.code == "private_address"


def test_one_private_answer_among_public_ones_refuses_the_host(monkeypatch):
    monkeypatch.setattr(safe_http.socket, "getaddrinfo", lambda host, port, **kw: PUBLIC + [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))])
    with pytest.raises(safe_http.UnsafeUrl):
        safe_http.check_url("https://evil.example.com")


def test_an_unknown_host_is_refused(monkeypatch):
    def boom(host, port, **kw):
        raise socket.gaierror("no such host")

    monkeypatch.setattr(safe_http.socket, "getaddrinfo", boom)
    with pytest.raises(safe_http.UnsafeUrl) as exc:
        safe_http.check_url("https://nowhere.example.com")
    assert exc.value.code == "unresolvable" and exc.value.retryable


def test_only_a_failed_lookup_may_be_tried_again(monkeypatch):
    def unnameable(host, port, **kw):  # what an empty or too long label gives
        raise UnicodeError("label empty or too long")

    for lookup, code in ((unnameable, "unresolvable"), (lambda host, port, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))], "private_address")):
        monkeypatch.setattr(safe_http.socket, "getaddrinfo", lookup)
        with pytest.raises(safe_http.UnsafeUrl) as exc:
            safe_http.check_url("https://nowhere.example.com")
        assert exc.value.code == code and not exc.value.retryable
    with pytest.raises(safe_http.UnsafeUrl) as exc:
        safe_http.check_url("http://acme.odoo.com")
    assert not exc.value.retryable


def test_a_lookup_that_fails_when_connecting_connects_to_nothing(monkeypatch):
    """The second lookup, by the connection itself, through requests and urllib3."""
    answers = [PUBLIC]

    def lookup(host, port, **kw):
        if answers:
            return answers.pop()
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    monkeypatch.setattr(safe_http.socket, "getaddrinfo", lookup)
    monkeypatch.setattr(safe_http.urllib3_connection, "create_connection", lambda *a, **kw: pytest.fail("connected"))
    with pytest.raises(safe_http.UnsafeUrl) as exc:
        safe_http.post_json("https://acme.example.com", {})
    assert exc.value.code == "unresolvable" and exc.value.retryable and not answers


def test_a_host_that_changes_its_answer_is_caught_when_connecting(monkeypatch):
    """DNS rebinding: public when the URL is saved, private when connected to."""
    assert safe_http.check_url("https://rebind.example.com") == ("rebind.example.com", 443)
    monkeypatch.setattr(safe_http.socket, "getaddrinfo", lambda host, port, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))])
    with pytest.raises(safe_http.UnsafeUrl):
        safe_http._connect(SimpleNamespace(_dns_host="rebind.example.com", port=443, timeout=1,
                                           source_address=None, socket_options=None))


def test_the_test_only_switch_allows_http_and_private_addresses(monkeypatch):
    monkeypatch.setattr(ConnectorsEnv, "CONNECTORS_ALLOW_PRIVATE_URLS", True)
    monkeypatch.setattr(safe_http.socket, "getaddrinfo", lambda host, port, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 9420))])
    assert safe_http.check_url("http://localhost:9420") == ("localhost", 9420)


# --- the Odoo provider, against a stand-in Odoo -----------------------------------------


class FakeOdoo:
    """Just enough of /jsonrpc: common.version, common.authenticate and
    object.execute_kw for res.partner and crm.lead."""

    def __init__(self, crm=True, login_ok=True):
        self.partners: dict[int, dict] = {}
        self.leads: dict[int, dict] = {}
        self.notes: list[tuple[int, dict]] = []
        self.calls: list[tuple[str, str, str]] = []
        self.crm, self.login_ok, self.next_id = crm, login_ok, 100
        self.fail_with: str | None = None

    def __call__(self, url, body):
        assert url.endswith("/jsonrpc")
        p = body["params"]
        service_, method, args = p["service"], p["method"], p["args"]
        if service_ == "common" and method == "version":
            return {"result": {"server_version": "18.0"}}
        if service_ == "common" and method == "authenticate":
            return {"result": 7 if self.login_ok and args[2] == API_KEY else False}
        db, uid, key, model, meth, a, kw = args
        assert uid == 7 and key == API_KEY
        self.calls.append((model, meth, json.dumps(a)))
        if self.fail_with:
            return {"error": {"data": {"name": self.fail_with, "message": "x"}}}
        if model == "crm.lead" and not self.crm:
            return {"error": {"data": {"name": "odoo.exceptions.UserError", "message": "Object crm.lead doesn't exist"}}}
        if meth == "fields_get":
            return {"result": {"id": {"type": "integer"}}}
        if model == "res.partner" and meth == "search":
            field, op, value = a[0][0]
            if op == "=ilike":
                value = value.replace("\\_", "_").replace("\\%", "%").replace("\\\\", "\\").lower()
            found = [i for i, r in self.partners.items() if str(r.get(field) or "").lower() == value]
            return {"result": found[: kw.get("limit", 10)]}
        if model == "res.partner" and meth == "create":
            self.next_id += 1
            self.partners[self.next_id] = a[0]
            return {"result": self.next_id}
        if model == "res.partner" and meth == "message_post":
            self.notes.append((a[0][0], kw))
            return {"result": [900 + len(self.notes)]}  # a list of ids, as Odoo answers over RPC
        if model == "crm.lead" and meth == "create":
            self.next_id += 1
            self.leads[self.next_id] = a[0]
            return {"result": self.next_id}
        raise AssertionError(f"unexpected call {model}.{meth}")


@pytest.fixture
def fake_odoo(monkeypatch):
    server = FakeOdoo()
    monkeypatch.setattr(odoo, "call_jsonrpc", server)
    return server


def _info(**config):
    cfg = odoo.OdooConfig(database="d", login="me@acme.com", **config)
    return ConnectionInfo(id=1, base_url="https://acme.odoo.com", config=cfg, secret=API_KEY)


def _response(**over):
    base = dict(submission_id=5, form_name="Visit <b>survey</b>", submitted_at="2026-12-11T10:00:00+00:00",
                score=40.0, first_name="Sam", last_name="Tester", email="Sam_T@Example.com", phone="+201000",
                link="https://app/submissions/5")
    base.update(over)
    return ResponseSummary(**base)


def test_odoo_is_registered_with_its_settings():
    provider = providers.get("odoo")
    assert provider is not None and provider.label == "Odoo"
    assert {f.name for f in provider.fields} == {"database", "login", "create_contacts", "lead_below_score"}
    assert [p.key for p in providers.all_providers()] == ["odoo"]


def test_a_known_contact_gets_a_note_and_no_duplicate(fake_odoo):
    fake_odoo.partners[3] = {"name": "Sam", "email": "sam_t@example.com"}
    external: dict = {}
    odoo.OdooProvider().push_response(_info(), _response(score=95), external)
    assert external == {"partner_id": 3, "note_id": 901}
    assert len(fake_odoo.partners) == 1 and not fake_odoo.leads
    partner_id, kwargs = fake_odoo.notes[0]
    assert partner_id == 3 and kwargs["subtype_xmlid"] == "mail.mt_note" and kwargs["message_type"] == "comment"
    assert kwargs["body"].startswith('Response to "Visit <b>survey</b>"')  # plain text: Odoo escapes it itself
    assert "Score: 95%" in kwargs["body"] and "https://app/submissions/5" in kwargs["body"]


def test_email_matching_does_not_treat_underscores_as_wildcards(fake_odoo):
    fake_odoo.partners[3] = {"name": "Other", "email": "samXt@example.com"}  # would match "Sam_t" as a pattern
    external: dict = {}
    odoo.OdooProvider().push_response(_info(), _response(score=95), external)
    assert external["partner_id"] != 3 and external["partner_created"] is True


def test_a_missing_contact_is_found_by_phone_then_created(fake_odoo):
    fake_odoo.partners[4] = {"name": "Sam", "phone": "+201000"}
    external: dict = {}
    odoo.OdooProvider().push_response(_info(), _response(score=95), external)
    assert external["partner_id"] == 4 and "partner_created" not in external
    fresh: dict = {}
    odoo.OdooProvider().push_response(_info(), _response(score=95, phone="+209999", email="new@example.com"), fresh)
    assert fresh["partner_created"] and fake_odoo.partners[fresh["partner_id"]] == {
        "name": "Sam Tester", "email": "new@example.com", "phone": "+209999"}


def test_without_create_contacts_an_unknown_customer_gets_no_contact(fake_odoo):
    external: dict = {}
    odoo.OdooProvider().push_response(_info(create_contacts=False), _response(score=95), external)
    assert "partner_id" not in external and external["nothing_to_send"] and not fake_odoo.notes


def test_a_low_score_opens_a_lead_on_the_contact(fake_odoo):
    external: dict = {}
    odoo.OdooProvider().push_response(_info(lead_below_score=50), _response(score=40), external)
    lead = fake_odoo.leads[external["lead_id"]]
    assert lead["partner_id"] == external["partner_id"] and lead["email_from"] == "Sam_T@Example.com"
    assert "40%" in lead["name"]


@pytest.mark.parametrize("score, threshold", [(50, 50), (80, 50), (None, 50), (10, None)])
def test_no_lead_at_or_above_the_threshold_or_without_a_score(fake_odoo, score, threshold):
    external: dict = {}
    odoo.OdooProvider().push_response(_info(lead_below_score=threshold), _response(score=score), external)
    assert not fake_odoo.leads and "lead_id" not in external


def test_without_the_crm_app_the_note_is_still_posted(fake_odoo):
    fake_odoo.crm = False
    external: dict = {}
    odoo.OdooProvider().push_response(_info(lead_below_score=50), _response(score=10), external)
    assert external["note_id"] and external["lead_skipped"] == "crm_missing" and not fake_odoo.leads
    assert odoo.OdooProvider().test(_info()).info["leads"] is False


def test_a_retry_repeats_no_step_that_already_worked(fake_odoo):
    fake_odoo.partners[3] = {"name": "Sam", "email": "sam_t@example.com"}
    external = {"partner_id": 3, "note_id": 901}
    odoo.OdooProvider().push_response(_info(lead_below_score=50), _response(score=10), external)
    assert fake_odoo.notes == [] and list(fake_odoo.leads) == [external["lead_id"]]
    before = len(fake_odoo.calls)
    odoo.OdooProvider().push_response(_info(lead_below_score=50), _response(score=10), external)
    assert len(fake_odoo.calls) == before and len(fake_odoo.leads) == 1


def test_a_refused_login_is_final_and_a_server_error_is_retried(fake_odoo, monkeypatch):
    fake_odoo.login_ok = False
    with pytest.raises(ProviderError) as exc:
        odoo.OdooProvider().push_response(_info(), _response(), {})
    assert exc.value.code == "auth_failed" and exc.value.retryable is False

    def down(url, body):
        raise safe_http.HttpFailure("server_error", retryable=True, status=502)

    monkeypatch.setattr(odoo, "call_jsonrpc", down)
    with pytest.raises(ProviderError) as exc:
        odoo.OdooProvider().test(_info())
    assert exc.value.retryable is True


def test_the_blocked_address_surfaces_as_a_final_error(monkeypatch):
    def blocked(url, body):
        raise safe_http.UnsafeUrl("private_address")

    monkeypatch.setattr(odoo, "call_jsonrpc", blocked)
    with pytest.raises(ProviderError) as exc:
        odoo.OdooProvider().test(_info())
    assert exc.value.code == "url_private_address" and not exc.value.retryable


# --- the API ----------------------------------------------------------------------------


@pytest.fixture
def store(monkeypatch):
    rows: dict[int, Connection] = {}
    links: dict[int, ConnectorLink] = {}
    forms = {7: 10, 8: 99}  # form id -> organisation

    def add(db, row):
        row.id = 200 + len(rows)
        row.created_at = AT
        rows[row.id] = row
        return row

    monkeypatch.setattr(repository, "list_connections", lambda db, org: [r for r in rows.values() if r.organisation_id == org])
    monkeypatch.setattr(repository, "count_connections", lambda db, org: len([r for r in rows.values() if r.organisation_id == org]))
    monkeypatch.setattr(repository, "get_connection", lambda db, cid: rows.get(cid))
    monkeypatch.setattr(repository, "add", add)
    monkeypatch.setattr(repository, "delete", lambda db, row: rows.pop(row.id))
    monkeypatch.setattr(repository, "counts_by_connection", lambda db, org: {})
    monkeypatch.setattr(repository, "forms_in_organisation",
                        lambda db, org, ids: {i for i in ids if forms.get(i) == org})
    monkeypatch.setattr(repository, "get_link", lambda db, lid: links.get(lid))
    monkeypatch.setattr(repository, "list_links", lambda db, org, cid, status, limit: [
        l for l in links.values() if l.organisation_id == org and l.connection_id == cid])
    return SimpleNamespace(rows=rows, links=links)


def _create(client, headers=ADMIN, **over):
    body = {"provider": "odoo", "name": "Acme Odoo", "url": "https://acme.odoo.com/", "secret": API_KEY,
            "config": {"database": "acme", "login": "me@acme.com", "lead_below_score": 60}, **over}
    return client.post("/connectors", headers=headers, json=body)


def test_creating_a_connection_stores_the_secret_encrypted_and_never_returns_it(client, db, store):
    res = _create(client)
    assert res.status_code == 201, res.text
    body = res.json()
    assert API_KEY not in res.text and body["secret_masked"] == "••••-key" and body["url"] == "https://acme.odoo.com"
    row = store.rows[body["id"]]
    assert row.organisation_id == 10 and API_KEY not in row.secret_encrypted
    assert secrets.decrypt(row.secret_encrypted, context=f"connection:10:{row.id}") == API_KEY
    listed = client.get("/connectors", headers=ADMIN)
    assert listed.status_code == 200 and API_KEY not in listed.text and "secret_encrypted" not in listed.text
    entry = next(e for e in db.added if isinstance(e, AuditEvent) and e.action == "connector.created")
    assert API_KEY not in json.dumps(entry.changes) + json.dumps(entry.data or {})


def test_the_organisation_comes_from_the_token_not_the_body(client, store):
    res = _create(client, organisation_id=99)
    assert res.status_code == 201
    assert store.rows[res.json()["id"]].organisation_id == 10


def test_only_holders_of_the_permissions_may_manage_connections(client, store):
    assert client.get("/connectors", headers=AGENT).status_code == 403
    assert client.get("/connectors/providers", headers=AGENT).status_code == 403
    assert _create(client, headers=READER).status_code == 403
    assert client.get("/connectors", headers=READER).status_code == 200
    made = _create(client).json()["id"]
    assert client.patch(f"/connectors/{made}", headers=READER, json={"name": "x"}).status_code == 403
    assert client.post(f"/connectors/{made}/test", headers=READER).status_code == 403
    assert client.delete(f"/connectors/{made}", headers=READER).status_code == 403


def test_a_manager_and_an_agent_do_not_hold_connector_permissions_by_default():
    from modules.roles.permissions import DEFAULT_ROLES

    for name, _, keys in DEFAULT_ROLES:
        if name != "admin":
            assert all(resource != "connectors" for resource, _ in keys)


def test_the_providers_list_describes_each_setting(client):
    res = client.get("/connectors/providers", headers=ADMIN)
    assert res.status_code == 200
    odoo_info = next(p for p in res.json() if p["key"] == "odoo")
    assert {f["name"] for f in odoo_info["fields"]} >= {"database", "login", "lead_below_score"}


@pytest.mark.parametrize("over, status, code", [
    ({"url": "http://acme.odoo.com"}, 422, "connectors.url_https_only"),
    ({"url": "https://user:pw@acme.odoo.com"}, 422, "connectors.url_credentials_in_url"),
    ({"provider": "salesforce"}, 422, "connectors.unknown_provider"),
    ({"config": {"database": "d"}}, 422, "connectors.config_invalid"),
    ({"config": {"database": "d", "login": "l", "lead_below_score": 120}}, 422, "connectors.config_invalid"),
    ({"config": {"database": "d", "login": "l", "bogus": 1}}, 422, "connectors.config_invalid"),
    ({"form_ids": [8]}, 404, "connectors.form_not_found"),  # another organisation's form
])
def test_bad_input_is_refused(client, store, over, status, code):
    res = _create(client, **over)
    assert res.status_code == status and res.json()["error"] == code, res.text
    assert not store.rows


def test_an_address_that_resolves_to_a_private_network_is_refused(client, store, monkeypatch):
    monkeypatch.setattr(safe_http.socket, "getaddrinfo", lambda host, port, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))])
    res = _create(client, url="https://metadata.example.com")
    assert res.status_code == 422 and res.json()["error"] == "connectors.url_private_address"


def test_an_address_that_cannot_be_looked_up_is_not_saved(client, store, monkeypatch):
    def boom(host, port, **kw):
        raise socket.gaierror(socket.EAI_NONAME, "no such host")

    monkeypatch.setattr(safe_http.socket, "getaddrinfo", boom)
    res = _create(client, url="https://mistyped.example.com")
    assert res.status_code == 422 and res.json()["error"] == "connectors.url_unresolvable" and not store.rows


def test_without_a_secrets_key_nothing_can_be_created(client, store, monkeypatch):
    monkeypatch.setattr(SecretsEnv, "SECRETS_KEY", "")
    res = _create(client)
    assert res.status_code == 503 and res.json()["error"] == "connectors.unavailable"


def test_an_organisation_has_a_limit(client, store, monkeypatch):
    monkeypatch.setattr(ConnectorsEnv, "CONNECTORS_MAX_PER_ORGANISATION", 1)
    assert _create(client).status_code == 201
    res = _create(client, name="second")
    assert res.status_code == 409 and res.json()["error"] == "connectors.too_many"


def test_changing_the_address_needs_the_credential_again(client, store):
    made = _create(client).json()["id"]
    res = client.patch(f"/connectors/{made}", headers=ADMIN, json={"url": "https://elsewhere.example.com"})
    assert res.status_code == 422 and res.json()["error"] == "connectors.secret_required_for_new_address"
    assert store.rows[made].base_url == "https://acme.odoo.com"
    ok = client.patch(f"/connectors/{made}", headers=ADMIN,
                      json={"url": "https://elsewhere.example.com", "secret": "another-secret-value"})
    assert ok.status_code == 200 and ok.json()["secret_masked"] == "••••alue"
    row = store.rows[made]
    assert secrets.decrypt(row.secret_encrypted, context=f"connection:10:{made}") == "another-secret-value"
    # the same host (a path or case change) keeps the stored credential
    same = client.patch(f"/connectors/{made}", headers=ADMIN, json={"url": "https://ELSEWHERE.example.com/odoo"})
    assert same.status_code == 200


def test_updating_without_a_secret_keeps_it_and_the_change_is_audited(client, db, store):
    made = _create(client).json()["id"]
    row = store.rows[made]
    kept = row.secret_encrypted
    res = client.patch(f"/connectors/{made}", headers=ADMIN, json={
        "name": "Renamed", "enabled": False, "config": {"database": "acme", "login": "me@acme.com"}})
    assert res.status_code == 200 and res.json()["name"] == "Renamed" and res.json()["enabled"] is False
    assert row.secret_encrypted == kept
    update = next(e for e in db.added if isinstance(e, AuditEvent) and e.action == "connector.updated")
    assert {"name", "enabled", "config"} <= set(update.changes)
    assert "me@acme.com" not in json.dumps(update.changes)  # the login is personal data: not shown


def test_replacing_the_secret_is_logged_without_it(client, db, store):
    made = _create(client).json()["id"]
    client.patch(f"/connectors/{made}", headers=ADMIN, json={"secret": "a-brand-new-secret-value"})
    entry = next(e for e in db.added if isinstance(e, AuditEvent) and e.action == "connector.secret_changed")
    assert "brand-new" not in json.dumps(entry.data) + json.dumps(entry.changes or {})


# --- isolation --------------------------------------------------------------------------


def test_another_organisations_connection_is_a_404_for_every_call(client, store):
    mine = _create(client).json()["id"]
    theirs = _create(client, headers=OTHER_ADMIN, name="Theirs").json()["id"]
    store.links[1] = ConnectorLink(id=1, organisation_id=99, connection_id=theirs, submission_id=5, status="failed")
    calls = [
        ("patch", f"/connectors/{theirs}", {"name": "hijack"}),
        ("delete", f"/connectors/{theirs}", None),
        ("post", f"/connectors/{theirs}/test", None),
        ("get", f"/connectors/{theirs}/links", None),
        ("post", f"/connectors/{theirs}/links/1/retry", None),
        # my own connection with their link id
        ("post", f"/connectors/{mine}/links/1/retry", None),
    ]
    for method, path, body in calls:
        res = getattr(client, method)(path, headers=ADMIN, **({"json": body} if body else {}))
        assert res.status_code == 404, f"{method} {path} -> {res.status_code}"
    assert theirs in store.rows and store.rows[theirs].name == "Theirs"
    assert [c["name"] for c in client.get("/connectors", headers=ADMIN).json()] == ["Acme Odoo"]
    assert [c["name"] for c in client.get("/connectors", headers=OTHER_ADMIN).json()] == ["Theirs"]


def test_a_failed_response_can_be_sent_again_only_when_failed(client, store):
    mine = _create(client).json()["id"]
    store.links[1] = ConnectorLink(id=1, organisation_id=10, connection_id=mine, submission_id=5, status="failed",
                                   attempts=6, last_error="timeout", external={}, created_at=AT)
    store.links[2] = ConnectorLink(id=2, organisation_id=10, connection_id=mine, submission_id=6, status="sent",
                                   attempts=1, external={}, created_at=AT)
    assert client.post(f"/connectors/{mine}/links/2/retry", headers=ADMIN).status_code == 409
    res = client.post(f"/connectors/{mine}/links/1/retry", headers=ADMIN)
    assert res.status_code == 200 and res.json()["status"] == "pending" and res.json()["attempts"] == 0


def test_testing_a_connection_reports_and_remembers_the_answer(client, store, fake_odoo):
    made = _create(client).json()["id"]
    ok = client.post(f"/connectors/{made}/test", headers=ADMIN)
    assert ok.status_code == 200 and ok.json()["ok"] is True and ok.json()["info"]["leads"] is True
    assert store.rows[made].last_check_ok is True
    fake_odoo.login_ok = False
    bad = client.post(f"/connectors/{made}/test", headers=ADMIN)
    assert bad.status_code == 200 and bad.json() == {"ok": False, "error": "auth_failed", "info": {}}
    assert store.rows[made].last_check_error == "auth_failed" and API_KEY not in bad.text


def test_a_secret_copied_onto_another_organisations_row_is_unreadable(client, store, fake_odoo):
    mine = _create(client).json()["id"]
    theirs = _create(client, headers=OTHER_ADMIN, name="Theirs").json()["id"]
    store.rows[theirs].secret_encrypted = store.rows[mine].secret_encrypted
    res = client.post(f"/connectors/{theirs}/test", headers=OTHER_ADMIN)
    assert res.status_code == 409 and res.json()["error"] == "connectors.secret_unreadable"


# --- the queue and the delivery job -----------------------------------------------------


def _submission(org=10, customer=True, contact=None, score=40.0, form_id=7):
    return SimpleNamespace(
        id=5, form_id=form_id, form=SimpleNamespace(organisation_id=org, name="Visit"),
        customer_id=4 if customer else None,
        customer=SimpleNamespace(first_name="Sam", last_name="Tester", email="sam@example.com", phone=None)
        if customer else None,
        contact=contact, score=score, submitted_at=AT,
    )


def test_the_handler_and_the_job_are_registered():
    assert "connectors.queue_response" in handlers_for("submission.submitted")
    assert "connectors.queue_response" in handlers_for("submission.late")
    job = JOBS["connectors.deliver"]
    assert job.every_seconds and job.every_seconds > 0


def test_a_customer_response_is_queued_for_the_organisations_own_connections_only(monkeypatch):
    queued = []
    mine = SimpleNamespace(id=1)
    monkeypatch.setattr(submissions_repo, "get_submission", lambda db, sid: _submission())
    seen = {}
    monkeypatch.setattr(repository, "enabled_for_form", lambda db, org, form: seen.update(org=org, form=form) or [mine])
    monkeypatch.setattr(repository, "add_link_once", lambda db, **kw: queued.append(kw) or True)
    assert service.enqueue_response(None, organisation_id=10, submission_id=5) == 1
    assert seen == {"org": 10, "form": 7} and queued[0]["organisation_id"] == 10 and queued[0]["connection_id"] == 1


@pytest.mark.parametrize("submission, org", [
    (_submission(org=99), 10),  # the response is another organisation's
    (_submission(customer=False), 10),  # an employee's or anonymous response
    (None, 10),
])
def test_other_responses_are_not_queued(monkeypatch, submission, org):
    monkeypatch.setattr(submissions_repo, "get_submission", lambda db, sid: submission)
    monkeypatch.setattr(repository, "enabled_for_form", lambda db, o, f: pytest.fail("no connection should be read"))
    assert service.enqueue_response(None, organisation_id=org, submission_id=5) == 0
    assert service.enqueue_response(None, organisation_id=None, submission_id=5) == 0


def _link(**over):
    base = dict(id=1, organisation_id=10, connection_id=200, submission_id=5, status="sending", attempts=1,
                external={}, last_error=None)
    base.update(over)
    return ConnectorLink(**base)


@pytest.fixture
def delivery(monkeypatch, fake_odoo):
    connection = Connection(id=200, organisation_id=10, provider="odoo", name="o", base_url="https://acme.odoo.com",
                            config={"database": "d", "login": "me@acme.com", "lead_below_score": 60},
                            enabled=True, secret_hint="")
    connection.secret_encrypted = secrets.encrypt(API_KEY, context="connection:10:200")
    state = SimpleNamespace(connection=connection, submission=_submission())
    monkeypatch.setattr(repository, "get_connection", lambda db, cid: state.connection)
    monkeypatch.setattr(submissions_repo, "get_submission", lambda db, sid: state.submission)
    return state


def test_delivery_sends_a_note_and_a_lead_and_marks_the_link_sent(delivery, fake_odoo):
    link = _link()
    service.send_one(None, link)
    assert link.status == "sent" and link.sent_at and link.last_error is None
    assert set(link.external) >= {"partner_id", "note_id", "lead_id"}
    assert next(iter(fake_odoo.partners.values()))["email"] == "sam@example.com"


def test_a_transient_failure_is_retried_later_with_backoff_then_given_up(delivery, fake_odoo, monkeypatch):
    fake_odoo.fail_with = "odoo.exceptions.SomethingElse"  # an unclassified Odoo error: retryable
    link = _link(attempts=1)
    before = datetime.now(timezone.utc)
    service.send_one(None, link)
    assert link.status == "pending" and link.last_error == "odoo_error" and link.next_attempt_at > before
    monkeypatch.setattr(ConnectorsEnv, "CONNECTORS_MAX_ATTEMPTS", 2)
    last = _link(attempts=2)
    service.send_one(None, last)
    assert last.status == "failed" and last.last_error == "odoo_error"


def test_a_failed_lookup_is_retried_later_and_a_private_address_is_not(delivery, monkeypatch):
    def down(host, port, **kw):
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    monkeypatch.setattr(odoo, "call_jsonrpc", lambda url, body: safe_http.post_json(url, body))
    monkeypatch.setattr(safe_http.socket, "getaddrinfo", down)
    link = _link()
    service.send_one(None, link)
    assert (link.status, link.last_error) == ("pending", "url_unresolvable")
    last = _link(attempts=ConnectorsEnv.CONNECTORS_MAX_ATTEMPTS)
    service.send_one(None, last)
    assert last.status == "failed"
    monkeypatch.setattr(safe_http.socket, "getaddrinfo", lambda host, port, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))])
    link = _link()
    service.send_one(None, link)
    assert (link.status, link.last_error) == ("failed", "url_private_address")


def test_a_refused_login_fails_at_once_and_keeps_no_secret_in_the_error(delivery, fake_odoo):
    fake_odoo.login_ok = False
    link = _link()
    service.send_one(None, link)
    assert link.status == "failed" and link.last_error == "auth_failed" and API_KEY not in json.dumps(link.external)


def test_steps_done_before_a_failure_are_kept_for_the_retry(delivery, fake_odoo):
    link = _link(external={"partner_id": 1, "note_id": 2})
    fake_odoo.partners[1] = {"email": "sam@example.com"}
    fake_odoo.fail_with = "odoo.exceptions.AccessError"  # the lead is refused: final
    service.send_one(None, link)
    assert link.status == "failed" and link.external["note_id"] == 2 and not fake_odoo.notes


def test_a_customer_with_no_contact_details_and_no_lead_is_skipped(delivery, fake_odoo):
    delivery.submission = _submission(score=95)
    delivery.submission.customer = SimpleNamespace(first_name="No", last_name="Contact", email="", phone=None)
    link = _link()
    service.send_one(None, link)
    assert link.status == "skipped" and link.last_error == "no_contact" and "nothing_to_send" not in link.external


@pytest.mark.parametrize("connection_org, submission_org", [(99, 10), (10, 99)])
def test_a_link_whose_parts_belong_to_different_organisations_is_never_sent(
    delivery, fake_odoo, connection_org, submission_org,
):
    delivery.connection.organisation_id = connection_org
    delivery.submission = _submission(org=submission_org)
    link = _link()
    service.send_one(None, link)
    assert link.status == "failed" and link.last_error == "organisation_mismatch" and not fake_odoo.calls


def test_a_connection_with_an_unreadable_secret_fails_without_calling_out(delivery, fake_odoo):
    delivery.connection.secret_encrypted = secrets.encrypt(API_KEY, context="connection:99:200")
    link = _link()
    service.send_one(None, link)
    assert link.status == "failed" and link.last_error == "secret_unreadable" and not fake_odoo.calls


def test_deliver_due_counts_each_outcome(delivery, fake_odoo, db, monkeypatch):
    links = [_link(id=1), _link(id=2, submission_id=6)]
    monkeypatch.setattr(repository, "claim_due", lambda db_, **kw: links)
    assert service.deliver_due(db) == {"sent": 2, "skipped": 0, "failed": 0, "retrying": 0}
    assert db.commits == 3


def test_a_request_while_the_providers_load_still_finds_them(monkeypatch):
    provider, seen = providers.get("odoo"), []
    monkeypatch.setattr(providers, "_loaded", False)
    monkeypatch.setattr(providers, "_providers", {})

    def importing(name):
        # a second request arrives before the first has them all
        if not seen:
            seen.append(None)
            seen[0] = providers.get("odoo")
        providers.register(provider)

    monkeypatch.setattr(providers.importlib, "import_module", importing)
    assert providers.get("odoo") is provider and seen == [provider]
