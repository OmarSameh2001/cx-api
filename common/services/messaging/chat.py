"""Team chat providers."""

import uuid
from urllib.parse import urlsplit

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
