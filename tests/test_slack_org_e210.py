"""E2.10 per-organisation Slack webhook: set/clear/test, admin only, never
returned, encrypted, validated, and one organisation's alerts never reach
another's webhook."""

import socket
from types import SimpleNamespace

import pytest

from common.services import messaging, safe_http, secrets
from common.services.messaging.base import Message, MessagingError
from config import ConnectorsEnv, SecretsEnv
from modules.audit.model import AuditEvent
from modules.notifications import service as notifications
from modules.organisations.model import Organisation
from modules.slack import repository as repo
from tests.conftest import employee_token

ADMIN = employee_token(id=1, organisation_id=10, is_admin=True)
STAFF = employee_token(id=2, organisation_id=10, permissions=["customers:read"])
OTHER_ADMIN = employee_token(id=1, organisation_id=99, is_admin=True)
URL_A = "https://hooks.slack.com/services/T000/B000/AAAAAAAAAAAAAAAA"
URL_B = "https://hooks.slack.com/services/T999/B999/BBBBBBBBBBBBBBBB"
REAL_POST = safe_http.post_json


@pytest.fixture
def world(monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setattr(SecretsEnv, "SECRETS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(ConnectorsEnv, "CONNECTORS_ALLOW_PRIVATE_URLS", False)
    w = SimpleNamespace(orgs={10: Organisation(id=10, name="Acme"), 99: Organisation(id=99, name="Other")}, posted=[])
    monkeypatch.setattr(repo, "get_organisation", lambda db, organisation_id: w.orgs.get(organisation_id))

    def post(url, payload, **kw):
        w.posted.append((url, payload))
        return "ok"

    monkeypatch.setattr(safe_http, "post_json", post)
    return w


def _audits(db):
    return [e for e in db.added if isinstance(e, AuditEvent) and e.action == "organisation.slack_changed"]


def test_admin_only(client, world):
    for method, path in (("get", "/slack"), ("delete", "/slack"), ("post", "/slack/test")):
        r = getattr(client, method)(path, headers=STAFF)
        assert r.status_code == 403 and r.json()["error"] == "slack.admin_only"
    assert client.put("/slack", json={"webhook_url": URL_A}, headers=STAFF).status_code == 403
    ar = client.get("/slack", headers={**STAFF, "Accept-Language": "ar"})
    assert "مسؤول المؤسسة" in ar.json()["detail"]
    assert world.orgs[10].slack_webhook_encrypted is None


def test_set_stores_encrypted_and_never_returns_it(client, db, world):
    r = client.put("/slack", json={"webhook_url": URL_A}, headers=ADMIN)
    assert r.status_code == 200
    assert r.json() == {"configured": True, "webhook_masked": "••••AAAA", "channel_on": False}
    assert URL_A not in r.text and "AAAAAAAAAAAAAAAA" not in r.text
    stored = world.orgs[10].slack_webhook_encrypted
    assert stored and "hooks.slack.com" not in stored
    assert client.get("/slack", headers=ADMIN).json() == r.json()
    [entry] = _audits(db)
    assert entry.organisation_id == 10 and URL_A not in str(entry.data)


@pytest.mark.parametrize("url", [
    "http://hooks.slack.com/services/T/B/x",            # not https
    "https://hooks.slack.com.evil.io/services/T/B/x",   # host is only a prefix
    "https://hooks.slack.com@evil.io/services/T/B/x",   # credentials trick
    "https://evil.io/hooks.slack.com/services/T/B/x",
    "https://hooks.slack.com:8443/services/T/B/x",
    "https://hooks.slack.com/other/T/B/x",
    "https://127.0.0.1/services/T/B/x",
    "https://169.254.169.254/services/T/B/x",
    "not a url",
])
def test_only_slack_webhooks_are_accepted(client, world, url):
    r = client.put("/slack", json={"webhook_url": url}, headers=ADMIN)
    assert r.status_code == 422 and r.json()["error"] == "slack.invalid_webhook"
    assert world.orgs[10].slack_webhook_encrypted is None


def test_private_hosts_only_with_the_test_switch(client, world, monkeypatch):
    url = "http://127.0.0.1:9999/services/T/B/x"
    assert client.put("/slack", json={"webhook_url": url}, headers=ADMIN).status_code == 422
    monkeypatch.setattr(ConnectorsEnv, "CONNECTORS_ALLOW_PRIVATE_URLS", True)
    assert client.put("/slack", json={"webhook_url": url}, headers=ADMIN).status_code == 200


@pytest.mark.parametrize("providers, on", [("", False), ("log", False), ("webhook", True), ("bot", True)])
def test_the_settings_say_whether_the_server_sends_on_slack(client, world, monkeypatch, providers, on):
    monkeypatch.setenv("SLACK_PROVIDERS", providers)
    assert client.get("/slack", headers=ADMIN).json()["channel_on"] is on


def test_clear(client, db, world):
    client.put("/slack", json={"webhook_url": URL_A}, headers=ADMIN)
    r = client.delete("/slack", headers=ADMIN)
    assert r.json() == {"configured": False, "webhook_masked": None, "channel_on": False}
    assert world.orgs[10].slack_webhook_encrypted is None
    assert [e.data["state"] for e in _audits(db)] == ["set", "cleared"]


def test_without_a_secrets_key_nothing_is_stored(client, world, monkeypatch):
    monkeypatch.setattr(SecretsEnv, "SECRETS_KEY", "")
    r = client.put("/slack", json={"webhook_url": URL_A}, headers=ADMIN)
    assert r.status_code == 503 and r.json()["error"] == "slack.unavailable"


def test_test_posts_to_the_callers_own_webhook_only(client, world):
    client.put("/slack", json={"webhook_url": URL_A}, headers=ADMIN)
    client.put("/slack", json={"webhook_url": URL_B}, headers=OTHER_ADMIN)
    assert client.post("/slack/test", headers=ADMIN).json() == {"ok": True, "error": None}
    assert [u for u, _ in world.posted] == [URL_A]
    client.post("/slack/test", headers=OTHER_ADMIN)
    assert [u for u, _ in world.posted] == [URL_A, URL_B]


def test_test_without_a_webhook_is_404(client, world):
    r = client.post("/slack/test", headers=ADMIN)
    assert r.status_code == 404 and r.json()["error"] == "slack.not_configured"


def test_test_reports_a_refusal_as_an_answer(client, world, monkeypatch):
    client.put("/slack", json={"webhook_url": URL_A}, headers=ADMIN)

    def refuse(*a, **kw):
        raise safe_http.HttpFailure("rejected", retryable=False, status=404)

    monkeypatch.setattr(safe_http, "post_json", refuse)
    assert client.post("/slack/test", headers=ADMIN).json() == {"ok": False, "error": "rejected"}


def _lookup_fails(*a, **kw):
    raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")


def _resolves_to(address):
    return lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]


@pytest.mark.parametrize("lookup,answer", [(_lookup_fails, "unreachable"), (_resolves_to("10.0.0.5"), "rejected")])
def test_a_failed_lookup_is_tried_again_and_a_private_address_is_not(client, world, monkeypatch, lookup, answer):
    client.put("/slack", json={"webhook_url": URL_A}, headers=ADMIN)
    monkeypatch.setattr(safe_http, "post_json", REAL_POST)
    monkeypatch.setattr(safe_http.socket, "getaddrinfo", lookup)
    assert client.post("/slack/test", headers=ADMIN).json() == {"ok": False, "error": answer}
    with pytest.raises(MessagingError) as caught:
        messaging.send(Message(channel="slack", to=URL_A, text="hi"), providers=["webhook"])
    assert caught.value.permanent is (answer == "rejected")


# --- isolation -------------------------------------------------------------------------


def test_each_organisation_reads_only_its_own_webhook(client, world):
    client.put("/slack", json={"webhook_url": URL_A}, headers=ADMIN)
    client.put("/slack", json={"webhook_url": URL_B}, headers=OTHER_ADMIN)
    assert notifications.slack_destination(None, 10) == URL_A
    assert notifications.slack_destination(None, 99) == URL_B
    assert notifications.slack_destination(None, 5) is None  # another organisation: none, no fallback


def test_a_webhook_copied_to_another_organisation_does_not_decrypt(client, world):
    client.put("/slack", json={"webhook_url": URL_A}, headers=ADMIN)
    world.orgs[99].slack_webhook_encrypted = world.orgs[10].slack_webhook_encrypted
    world.orgs[99].slack_webhook_hint = "AAAA"
    assert notifications.slack_destination(None, 99) is None


def test_other_admins_clear_does_not_touch_mine(client, world):
    client.put("/slack", json={"webhook_url": URL_A}, headers=ADMIN)
    client.delete("/slack", headers=OTHER_ADMIN)
    assert notifications.slack_destination(None, 10) == URL_A


def test_an_event_for_org_a_goes_to_a_not_b(client, db, world, monkeypatch):
    monkeypatch.setenv("SLACK_PROVIDERS", "webhook")
    client.put("/slack", json={"webhook_url": URL_A}, headers=ADMIN)
    client.put("/slack", json={"webhook_url": URL_B}, headers=OTHER_ADMIN)
    monkeypatch.setattr(notifications.repository, "recipients",
                        lambda db, organisation_id, employee_ids: [SimpleNamespace(id=2, email=None, phone=None, locale="en")])
    monkeypatch.setattr(notifications.repository, "add", lambda db, rows: None)
    _, deliveries = notifications.notify(db, organisation_id=10, recipient_ids=[2], template="task.assigned",
                                         channels=["slack"])
    [d] = deliveries
    # the secret is never copied into the delivery row...
    assert d.address == notifications.SLACK_ADDRESS and "hooks.slack" not in d.address
    # ...it is read when sending, for the delivery's own organisation
    d.id = 1
    session = SimpleNamespace()
    monkeypatch.setattr(notifications, "object_session", lambda row: session)
    seen = []
    monkeypatch.setattr(notifications, "slack_destination", lambda s, org_id: seen.append(org_id) or {10: URL_A, 99: URL_B}[org_id])
    assert notifications.message_for(d).to == URL_A and seen == [10]
    d.organisation_id = 99
    assert notifications.message_for(d).to == URL_B


def test_a_cleared_webhook_stops_pending_deliveries(world, client, monkeypatch):
    client.put("/slack", json={"webhook_url": URL_A}, headers=ADMIN)
    client.delete("/slack", headers=ADMIN)
    row = SimpleNamespace(id=1, organisation_id=10, channel="slack", address=notifications.SLACK_ADDRESS,
                          template="task.assigned", params=None, locale="en", link=None)
    monkeypatch.setattr(notifications, "object_session", lambda r: SimpleNamespace())
    assert notifications.message_for(row).to == ""


def test_the_provider_refuses_a_non_slack_address(monkeypatch):
    from common.services import messaging
    from common.services.messaging.base import Message, MessagingError

    monkeypatch.setattr(ConnectorsEnv, "CONNECTORS_ALLOW_PRIVATE_URLS", False)
    for to in ("", "https://hooks.slack.com.evil.io/services/x", "http://hooks.slack.com/services/x"):
        with pytest.raises(MessagingError):
            messaging.send(Message(channel="slack", to=to, text="hi"), providers=["webhook"])
