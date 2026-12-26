"""Team chat providers."""

import json
import re
import uuid
from urllib.parse import parse_qs, urlsplit

from loguru import logger

from common.services import safe_http
from config import ConnectorsEnv

from .base import ConfigError, Message, MessagingError, Provider, SendResult
from .http import post
from .registry import provider


SLACK_HOST = "hooks.slack.com"


def is_slack_webhook(url: str) -> bool:
    """https://hooks.slack.com/services/... exactly: the host is compared
    whole (not a prefix, so hooks.slack.com.evil.io and user@ tricks fail),
    no credentials, default port. Tests may use a stand-in on this machine
    (CONNECTORS_ALLOW_PRIVATE_URLS lets localhost through, and nothing else)."""
    try:
        parts = urlsplit(url.strip())
        host, port = parts.hostname, parts.port
    except ValueError:
        return False
    if not host or parts.username or parts.password or parts.fragment:
        return False
    if ConnectorsEnv.CONNECTORS_ALLOW_PRIVATE_URLS:
        # a stand-in on this machine, and only that: not any host
        return (
            parts.scheme in ("http", "https") and host in ("localhost", "127.0.0.1", "::1")
            and parts.path.startswith("/services/")
        )
    return (
        parts.scheme == "https" and host == SLACK_HOST and port in (None, 443)
        and parts.path.startswith("/services/")
    )


# Where a Teams Workflows webhook ("When a Teams webhook request is received")
# or a Logic Apps trigger lives, and the path each gives. The old connector
# addresses (*.webhook.office.com) were retired in 2026 and are refused.
TEAMS_HOSTS = {
    ".environment.api.powerplatform.com": re.compile(
        r"/powerautomate/automations/direct/(cu/[^/]+/)?workflows/[^/]+/triggers/[^/]+/paths/invoke"
    ),
    ".logic.azure.com": re.compile(r"/workflows/[^/]+/triggers/[^/]+/paths/invoke"),
}


def is_teams_webhook(url: str) -> bool:
    """https, one of TEAMS_HOSTS as the end of the host (with its leading dot),
    its trigger path and the signature in the query; no credentials, no
    fragment, default port. Only printable ASCII and a plain host name: a
    backslash would be read as the end of the host by the HTTP library, though
    not by urlsplit. Tests may use a stand-in on this machine, as for Slack."""
    url = url.strip()
    if not re.fullmatch(r"[!-~]+", url) or "\\" in url:
        return False
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return False
    if not host or parts.username is not None or parts.password is not None or "#" in url:
        return False
    if not any(value for value in parse_qs(parts.query).get("sig", [])):
        return False
    if ConnectorsEnv.CONNECTORS_ALLOW_PRIVATE_URLS:
        return (
            parts.scheme in ("http", "https") and host in ("localhost", "127.0.0.1", "::1")
            and any(path.fullmatch(parts.path) for path in TEAMS_HOSTS.values())
        )
    if parts.scheme != "https" or port not in (None, 443):
        return False
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)*", host):  # no empty label
        return False
    return any(host.endswith(suffix) and path.fullmatch(parts.path) for suffix, path in TEAMS_HOSTS.items())


def _text(message: Message) -> str:
    """The subject in bold and the text, as Slack reads them. Both can hold
    what a respondent wrote, so <, > and & are escaped: <!channel> would call
    everybody, and <url|label> hides where a link goes. The app's links are
    plain addresses, which Slack still makes clickable."""
    def plain(text: str) -> str:
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    text = plain(message.text)
    return f"*{plain(message.subject)}*\n{text}" if message.subject else text


def post_webhook(url: str, text: str, *, provider: str = "webhook") -> None:
    """Posts to a webhook through the SSRF-safe client. Slack answers "ok"."""
    if not is_slack_webhook(url):
        raise ConfigError("no Slack webhook URL for this organisation", provider=provider)
    try:
        safe_http.post_json(url, {"text": text}, text_reply=True)
    except safe_http.UnsafeUrl as exc:
        if exc.retryable:
            raise MessagingError(f"slack: {exc.code}", provider=provider)
        raise ConfigError(f"Slack webhook refused: {exc.code}", provider=provider)
    except safe_http.HttpFailure as exc:
        raise MessagingError(f"slack: {exc.code}", permanent=not exc.retryable, provider=provider)


@provider("slack", "webhook")
class SlackWebhook(Provider):
    """A Slack incoming webhook: the message's `to`, the organisation's own
    webhook URL. There is no shared default: every organisation's alerts
    would end up in the same channel."""

    def send(self, message: Message) -> SendResult:
        post_webhook(message.to, _text(message), provider=self.name)
        return SendResult(self.name, None)


@provider("slack", "bot")
class SlackBot(Provider):
    """A Slack app's bot token: SLACK_BOT_TOKEN; `to` is the organisation's
    own channel id or name. There is no shared default channel, for the same
    reason as the webhook's."""

    def send(self, message: Message) -> SendResult:
        (token,) = self.config.require("BOT_TOKEN")
        channel = message.to
        if not channel or channel.startswith("https://"):
            raise ConfigError("no Slack channel for this organisation", provider=self.name)
        res = post(self.name, "https://slack.com/api/chat.postMessage",
                   json={"channel": channel, "text": _text(message)},
                   headers={"Authorization": f"Bearer {token}"})
        body = res.json() if res.content else {}
        if not body.get("ok"):
            error = body.get("error", "unknown error")
            raise MessagingError(f"slack: {error}", permanent=error not in ("ratelimited", "internal_error"),
                                 provider=self.name)
        return SendResult(self.name, body.get("ts"))


@provider("slack", "log")
class LogSlack(Provider):
    def send(self, message: Message) -> SendResult:
        logger.info("slack (not sent) to {}: {}", message.to or "default", message.text)
        return SendResult(self.name, f"log-{uuid.uuid4()}")


# Teams refuses a message over 28 KB
TEAMS_MAX_BYTES = 28 * 1024
_OPEN_LABEL = {"en": "Open", "ar": "فتح"}


def _literal(text: str) -> str:
    """A TextRun shows Markdown as written, but not every Teams client keeps to
    that. A zero-width space, which nobody sees, breaks what could hide where a
    link goes, look like a mention or be read as a date function."""
    return text.replace("](", "]\u200b(").replace("<", "<\u200b").replace("{{", "{\u200b{")


def teams_payload(text: str, *, title: str | None = None, link: str | None = None, locale: str = "en") -> dict:
    """The message a Workflows webhook posts: one Adaptive Card. The words go in
    TextRuns, which take no Markdown, and no mention entities are sent, so
    nothing a respondent wrote can become markup or call anybody. Cut to fit."""
    title, text = _literal(title or "")[:300], _literal(text)

    def card() -> dict:
        body = [
            {"type": "RichTextBlock", "inlines": [{"type": "TextRun", "text": part, **style}]}
            for part, style in ((title, {"weight": "Bolder", "size": "Medium"}), (text, {}))
            if part
        ]
        content: dict = {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "type": "AdaptiveCard", "version": "1.2", "body": body,
        }
        if link and link.startswith(("https://", "http://")):
            content["actions"] = [{"type": "Action.OpenUrl", "title": _OPEN_LABEL.get(locale, "Open"), "url": link}]
        return {"type": "message", "attachments": [
            {"contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": content},
        ]}

    payload = card()
    # measured as it is sent: JSON with every non-ASCII character escaped
    while len(json.dumps(payload)) > TEAMS_MAX_BYTES and len(text) > 1:
        text = text[: len(text) * 4 // 5] + "\u2026"
        payload = card()
    return payload


def post_card(
    url: str, text: str, *, title: str | None = None, link: str | None = None, locale: str = "en",
    provider: str = "webhook",
) -> None:
    """Posts a card to a Teams webhook through the SSRF-safe client. Workflows
    answers 202 (or 200) with nothing to read. No error carries the address:
    its signature is a secret."""
    if not is_teams_webhook(url):
        raise ConfigError("no Teams webhook URL for this organisation", provider=provider)
    try:
        safe_http.post_json(url, teams_payload(text, title=title, link=link, locale=locale), text_reply=True)
    except safe_http.UnsafeUrl as exc:
        if exc.retryable:
            raise MessagingError(f"teams: {exc.code}", provider=provider)
        raise ConfigError(f"Teams webhook refused: {exc.code}", provider=provider)
    except safe_http.HttpFailure as exc:
        raise MessagingError(f"teams: {exc.code}", permanent=not exc.retryable, provider=provider)


@provider("teams", "webhook")
class TeamsWebhook(Provider):
    """A Teams Workflows webhook: the message's `to`, the organisation's own
    webhook URL, never a shared one. extra["link"] becomes the card's button."""

    def send(self, message: Message) -> SendResult:
        post_card(message.to, message.text, title=message.subject, link=message.extra.get("link"),
                  locale=message.locale, provider=self.name)
        return SendResult(self.name, None)


@provider("teams", "log")
class LogTeams(Provider):
    def send(self, message: Message) -> SendResult:
        # `to` is the webhook with its signature: not logged
        logger.info("teams (not sent): {}", message.text)
        return SendResult(self.name, f"log-{uuid.uuid4()}")

