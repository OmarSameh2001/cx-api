"""T3.6.7 per-organisation Teams webhook: set/clear/test, admin only, never
returned, encrypted, validated, the card can't carry markup, and one
organisation's alerts never reach another's webhook."""

import json
import socket
from types import SimpleNamespace

import pytest

from common.services import messaging, safe_http, secrets
from common.services.messaging import chat
from common.services.messaging.base import Message, MessagingError
from config import ConnectorsEnv, SecretsEnv
from modules.audit.model import AuditEvent
from modules.notifications import service as notifications
from modules.organisations.model import Organisation
from modules.teams import repository as repo
from tests.conftest import employee_token

ADMIN = employee_token(id=1, organisation_id=10, is_admin=True)
STAFF = employee_token(id=2, organisation_id=10, permissions=["customers:read"])
OTHER_ADMIN = employee_token(id=1, organisation_id=99, is_admin=True)


def _url(secret: str) -> str:
    return (
        "https://default0123456789abcdef0123456789ab.12.environment.api.powerplatform.com:443"
        "/powerautomate/automations/direct/workflows/0123456789abcdef0123456789abcdef"
        f"/triggers/manual/paths/invoke?api-version=1&sp=%2Ftriggers%2Fmanual%2Frun&sv=1.0&sig={secret}"
    )


URL_A = _url("A" * 43)
URL_B = _url("B" * 43)
LOGIC = ("https://prod-12.westeurope.logic.azure.com:443/workflows/0123abcd/triggers/manual/paths/invoke"
         "?api-version=2016-06-01&sig=CCCC")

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
        return ""  # Workflows answers 202 with an empty body

    monkeypatch.setattr(safe_http, "post_json", post)
    return w


def _audits(db):
    return [e for e in db.added if isinstance(e, AuditEvent) and e.action == "organisation.teams_changed"]


def _card(payload):
    [attachment] = payload["attachments"]
    assert payload["type"] == "message"
    assert attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
    return attachment["content"]


def _runs(payload):
    return [run for block in _card(payload)["body"] for run in block["inlines"]]


def test_admin_only(client, world):
    for method, path in (("get", "/teams"), ("delete", "/teams"), ("post", "/teams/test")):
        r = getattr(client, method)(path, headers=STAFF)
        assert r.status_code == 403 and r.json()["error"] == "teams.admin_only"
    assert client.put("/teams", json={"webhook_url": URL_A}, headers=STAFF).status_code == 403
    ar = client.get("/teams", headers={**STAFF, "Accept-Language": "ar"})
    assert "مسؤول المؤسسة" in ar.json()["detail"]
    assert world.orgs[10].teams_webhook_encrypted is None


@pytest.mark.parametrize("url", [URL_A, LOGIC, _url("AAAA").replace("direct/", "direct/cu/20/")])
def test_set_stores_encrypted_and_never_returns_it(client, db, world, url):
    r = client.put("/teams", json={"webhook_url": url}, headers=ADMIN)
    assert r.status_code == 200
    assert r.json() == {"configured": True, "webhook_masked": "••••" + url[-4:], "channel_on": False}
    assert url not in r.text and "workflows" not in r.text
    stored = world.orgs[10].teams_webhook_encrypted
    assert stored and "workflows" not in stored
    assert client.get("/teams", headers=ADMIN).json() == r.json()
    [entry] = _audits(db)
    assert entry.organisation_id == 10 and "workflows" not in str(entry.data)


_PATH = "/workflows/abc/triggers/manual/paths/invoke?sig=x"


@pytest.mark.parametrize("url", [
    "http://p.westeurope.logic.azure.com" + _PATH,               # not https
    "https://p.logic.azure.com.evil.io" + _PATH,                 # the suffix isn't the end
    "https://evillogic.azure.com" + _PATH,                       # no dot before the suffix
    "https://logic.azure.com" + _PATH,
    "https://.logic.azure.com" + _PATH,                          # an empty label, before the suffix...
    "https://a..logic.azure.com" + _PATH,
    "https://.a.logic.azure.com" + _PATH,                        # ...and elsewhere
    "https://a..b.logic.azure.com" + _PATH,
    URL_A.replace("https://default0123456789abcdef0123456789ab.12.", "https://."),
    "https://p.logic.azure.com@evil.io" + _PATH,                 # credentials trick
    "https://user@p.logic.azure.com" + _PATH,
    "https://@p.logic.azure.com" + _PATH,
    "https://evil.io\\\\.logic.azure.com" + _PATH,               # a backslash ends the host for urllib3
    "https://evil.io/p.logic.azure.com" + _PATH,
    "https://evil.io%2f.logic.azure.com" + _PATH,
    "https://p.logic.azure.com:8443" + _PATH,
    "https://p.logic.azure.com" + _PATH + "#x",
    "https://p.logic.azure.com" + _PATH + "#",
    "https://p.logic.azure.com/workflows/abc/triggers/manual/paths/invoke",          # no signature
    "https://p.logic.azure.com/workflows/abc/triggers/manual/paths/invoke?sig=",
    "https://p.logic.azure.com/other?sig=x",
    "https://p.logic.azure.com/powerautomate/automations/direct" + _PATH,            # the other host's path
    "https://e.environment.api.powerplatform.com" + _PATH,
    "https://acme.webhook.office.com/webhookb2/x/IncomingWebhook/y/z",               # retired connectors
    "https://hooks.slack.com/services/T/B/x",
    "https://127.0.0.1" + _PATH,
    "https://169.254.169.254" + _PATH,
    "https://p.logic.azure.com/wor kflows/abc/triggers/manual/paths/invoke?sig=x",
    "not a url",
])
def test_only_workflow_webhooks_are_accepted(client, world, url):
    r = client.put("/teams", json={"webhook_url": url}, headers=ADMIN)
    assert r.status_code == 422 and r.json()["error"] == "teams.invalid_webhook"
    assert world.orgs[10].teams_webhook_encrypted is None


def test_a_long_workflow_url_fits_and_a_longer_one_is_not_echoed(client, world):
    assert client.put("/teams", json={"webhook_url": _url("s" * 600)}, headers=ADMIN).status_code == 200
    r = client.put("/teams", json={"webhook_url": _url("SECRET" * 400)}, headers=ADMIN)
    assert r.status_code == 422 and "SECRET" not in r.text


def test_private_hosts_only_with_the_test_switch(client, world, monkeypatch):
    url = "http://127.0.0.1:9999" + _PATH
    assert client.put("/teams", json={"webhook_url": url}, headers=ADMIN).status_code == 422
    monkeypatch.setattr(ConnectorsEnv, "CONNECTORS_ALLOW_PRIVATE_URLS", True)
    assert client.put("/teams", json={"webhook_url": url}, headers=ADMIN).status_code == 200
    # still only this machine
    r = client.put("/teams", json={"webhook_url": "http://evil.io" + _PATH}, headers=ADMIN)
    assert r.status_code == 422


@pytest.mark.parametrize("providers, on", [("", False), ("log", False), ("webhook", True), ("log,webhook", True)])
def test_the_settings_say_whether_the_server_sends_on_teams(client, world, monkeypatch, providers, on):
    """A test goes straight to the webhook, so it can succeed while no alert is ever sent."""
    monkeypatch.setenv("TEAMS_PROVIDERS", providers)
    assert client.get("/teams", headers=ADMIN).json()["channel_on"] is on
    assert client.put("/teams", json={"webhook_url": URL_A}, headers=ADMIN).json()["channel_on"] is on


def test_clear(client, db, world):
    client.put("/teams", json={"webhook_url": URL_A}, headers=ADMIN)
    r = client.delete("/teams", headers=ADMIN)
    assert r.json() == {"configured": False, "webhook_masked": None, "channel_on": False}
    assert world.orgs[10].teams_webhook_encrypted is None
    assert [e.data["state"] for e in _audits(db)] == ["set", "cleared"]


def test_without_a_secrets_key_nothing_is_stored(client, world, monkeypatch):
    monkeypatch.setattr(SecretsEnv, "SECRETS_KEY", "")
    r = client.put("/teams", json={"webhook_url": URL_A}, headers=ADMIN)
    assert r.status_code == 503 and r.json()["error"] == "teams.unavailable"


def test_test_posts_a_card_to_the_callers_own_webhook_only(client, world):
    client.put("/teams", json={"webhook_url": URL_A}, headers=ADMIN)
    client.put("/teams", json={"webhook_url": URL_B}, headers=OTHER_ADMIN)
    assert client.post("/teams/test", headers=ADMIN).json() == {"ok": True, "error": None}
    assert [u for u, _ in world.posted] == [URL_A]
    assert "Teams alerts are connected" in _runs(world.posted[0][1])[0]["text"]
    client.post("/teams/test", headers=OTHER_ADMIN)
    assert [u for u, _ in world.posted] == [URL_A, URL_B]


def test_test_without_a_webhook_is_404(client, world):
    r = client.post("/teams/test", headers=ADMIN)
    assert r.status_code == 404 and r.json()["error"] == "teams.not_configured"


def _answers(monkeypatch, status: int) -> None:
    """The real safe_http client, with only the network replaced."""
    class Reply:
        status_code = status
        raw = SimpleNamespace(stream=lambda size, decode_content: iter(()))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(ConnectorsEnv, "CONNECTORS_ALLOW_PRIVATE_URLS", False)
    monkeypatch.setattr(safe_http, "check_url", lambda url: ("h", 443))
    monkeypatch.setattr(safe_http, "_session",
                        lambda: SimpleNamespace(post=lambda *a, **kw: Reply(), close=lambda: None))


@pytest.mark.parametrize("status,retryable", [(400, False), (401, False), (404, False), (429, True), (502, True)])
def test_refusals_and_retries_never_carry_the_address(monkeypatch, status, retryable):
    _answers(monkeypatch, status)
    with pytest.raises(MessagingError) as caught:
        messaging.send(Message(channel="teams", to=URL_A, text="hi"), providers=["webhook"])
    assert caught.value.permanent is (not retryable)
    assert "sig=" not in str(caught.value) and "AAAA" not in str(caught.value)


@pytest.mark.parametrize("status", [200, 202])
def test_accepted_with_an_empty_body(monkeypatch, status):
    _answers(monkeypatch, status)
    assert messaging.send(Message(channel="teams", to=URL_A, text="hi"), providers=["webhook"]).provider == "webhook"


@pytest.mark.parametrize("retryable,answer", [(False, "rejected"), (True, "unreachable")])
def test_test_reports_a_failure_as_an_answer(client, world, monkeypatch, retryable, answer):
    client.put("/teams", json={"webhook_url": URL_A}, headers=ADMIN)

    def refuse(*a, **kw):
        raise safe_http.HttpFailure("x", retryable=retryable)

    monkeypatch.setattr(safe_http, "post_json", refuse)
    r = client.post("/teams/test", headers=ADMIN)
    assert r.json() == {"ok": False, "error": answer}


def _lookup_fails(*a, **kw):
    raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")


def _resolves_to(address):
    return lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]


@pytest.mark.parametrize("lookup,answer", [(_lookup_fails, "unreachable"), (_resolves_to("10.0.0.5"), "rejected")])
def test_a_failed_lookup_is_tried_again_and_a_private_address_is_not(client, world, monkeypatch, lookup, answer):
    client.put("/teams", json={"webhook_url": URL_A}, headers=ADMIN)
    monkeypatch.setattr(safe_http, "post_json", REAL_POST)
    monkeypatch.setattr(safe_http.socket, "getaddrinfo", lookup)
    assert client.post("/teams/test", headers=ADMIN).json() == {"ok": False, "error": answer}
    with pytest.raises(MessagingError) as caught:
        messaging.send(Message(channel="teams", to=URL_A, text="hi"), providers=["webhook"])
    assert caught.value.permanent is (answer == "rejected")
    assert "sig=" not in str(caught.value) and "powerplatform" not in str(caught.value)


# --- the card ----------------------------------------------------------------------------


def test_the_card_carries_title_text_and_link(world):
    messaging.send(Message(channel="teams", to=URL_A, subject="New response", text="Sara answered.",
                           extra={"link": "https://cx.example/submissions/5"}, locale="ar"), providers=["webhook"])
    [(url, payload)] = world.posted
    assert url == URL_A
    assert [r["text"] for r in _runs(payload)] == ["New response", "Sara answered."]
    assert _card(payload)["actions"] == [
        {"type": "Action.OpenUrl", "title": "فتح", "url": "https://cx.example/submissions/5"}
    ]


def test_what_a_respondent_wrote_is_not_markup_or_a_mention(world):
    messaging.send(Message(
        channel="teams", to=URL_A, subject="<at>everyone</at>",
        text="[the app](https://evil.io) **bold** {{DATE(2017-02-14T06:00:00Z)}}",
    ), providers=["webhook"])
    [(_, payload)] = world.posted
    # TextRuns take no Markdown; no TextBlock, no mention entities
    assert {b["type"] for b in _card(payload)["body"]} == {"RichTextBlock"}
    assert "msteams" not in json.dumps(payload) and "actions" not in _card(payload)
    text = json.dumps([r["text"] for r in _runs(payload)], ensure_ascii=False)
    assert "<at>" not in text and "](" not in text and "{{" not in text


def test_a_long_message_is_cut_to_the_size_limit(world):
    messaging.send(Message(channel="teams", to=URL_A, subject="ع" * 1000, text="ع" * 100_000), providers=["webhook"])
    [(_, payload)] = world.posted
    assert len(json.dumps(payload)) <= chat.TEAMS_MAX_BYTES
    assert _runs(payload)[1]["text"].endswith("\u2026")


def test_the_log_provider_leaves_the_address_out():
    from loguru import logger

    lines = []
    sink = logger.add(lines.append)
    messaging.send(Message(channel="teams", to=URL_A, text="hi"), providers=["log"])
    logger.remove(sink)
    assert lines and "sig=" not in "".join(lines)


def test_the_provider_refuses_a_non_teams_address(monkeypatch):
    monkeypatch.setattr(ConnectorsEnv, "CONNECTORS_ALLOW_PRIVATE_URLS", False)
    for to in ("", "https://p.logic.azure.com.evil.io" + _PATH, "http://p.logic.azure.com" + _PATH):
        with pytest.raises(MessagingError):
            messaging.send(Message(channel="teams", to=to, text="hi"), providers=["webhook"])


# --- isolation -------------------------------------------------------------------------


def test_each_organisation_reads_only_its_own_webhook(client, world):
    client.put("/teams", json={"webhook_url": URL_A}, headers=ADMIN)
    client.put("/teams", json={"webhook_url": URL_B}, headers=OTHER_ADMIN)
    assert notifications.teams_destination(None, 10) == URL_A
    assert notifications.teams_destination(None, 99) == URL_B
    assert notifications.teams_destination(None, 5) is None  # no fallback


def test_a_webhook_copied_to_another_organisation_does_not_decrypt(client, world):
    client.put("/teams", json={"webhook_url": URL_A}, headers=ADMIN)
    world.orgs[99].teams_webhook_encrypted = world.orgs[10].teams_webhook_encrypted
    assert notifications.teams_destination(None, 99) is None


def test_other_admins_clear_does_not_touch_mine(client, world):
    client.put("/teams", json={"webhook_url": URL_A}, headers=ADMIN)
    client.delete("/teams", headers=OTHER_ADMIN)
    assert notifications.teams_destination(None, 10) == URL_A


def test_notify_posts_once_and_only_to_its_own_organisation(client, db, world, monkeypatch):
    monkeypatch.setenv("TEAMS_PROVIDERS", "webhook")
    client.put("/teams", json={"webhook_url": URL_A}, headers=ADMIN)
    client.put("/teams", json={"webhook_url": URL_B}, headers=OTHER_ADMIN)
    people = [SimpleNamespace(id=i, email=None, phone=None, preferred_locale=None) for i in (2, 3)]
    monkeypatch.setattr(notifications.repository, "recipients", lambda db, organisation_id, employee_ids: people)
    monkeypatch.setattr(notifications.repository, "add", lambda db, rows: None)
    _, deliveries = notifications.notify(db, organisation_id=10, recipient_ids=[2, 3], template="task.assigned",
                                         params={"task": "Call", "due": "today"}, link="/tasks/1", channels=["teams"])
    [d] = deliveries
    # the secret is never copied into the delivery row...
    assert d.address == notifications.TEAMS_ADDRESS and d.recipient_id is None
    # ...it is read when sending, for the delivery's own organisation
    d.id, d.attempts = 1, 1
    monkeypatch.setattr(notifications, "object_session", lambda row: SimpleNamespace())
    notifications.send_one(d)
    assert d.status == "sent" and [u for u, _ in world.posted] == [URL_A]
    assert _card(world.posted[0][1])["actions"][0]["url"].endswith("/tasks/1")
    d.organisation_id = 99
    assert notifications.message_for(d).to == URL_B


def test_without_a_webhook_nothing_is_queued_and_a_cleared_one_stops_sending(client, db, world, monkeypatch):
    monkeypatch.setenv("TEAMS_PROVIDERS", "webhook")
    client.put("/teams", json={"webhook_url": URL_B}, headers=OTHER_ADMIN)
    monkeypatch.setattr(notifications.repository, "recipients",
                        lambda db, organisation_id, employee_ids: [SimpleNamespace(id=2, email=None, phone=None)])
    monkeypatch.setattr(notifications.repository, "add", lambda db, rows: None)
    _, deliveries = notifications.notify(db, organisation_id=10, recipient_ids=[2], template="task.assigned",
                                         channels=["teams"])
    assert deliveries == []
    row = SimpleNamespace(id=1, organisation_id=10, channel="teams", address=notifications.TEAMS_ADDRESS,
                          template="task.assigned", params=None, locale="en", link=None)
    monkeypatch.setattr(notifications, "object_session", lambda r: SimpleNamespace())
    assert notifications.message_for(row).to == ""
