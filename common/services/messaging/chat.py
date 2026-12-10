"""Team chat providers."""

import uuid

from loguru import logger

from .base import ConfigError, Message, MessagingError, Provider, SendResult
from .http import post
from .registry import provider


@provider("slack", "webhook")
class SlackWebhook(Provider):
    """A Slack incoming webhook: the message's `to`, the organisation's own
    webhook URL. There is no shared default: every organisation's alerts
    would end up in the same channel."""

    def send(self, message: Message) -> SendResult:
        url = message.to
        if not url.startswith("https://hooks.slack.com/"):
            raise ConfigError("no Slack webhook URL for this organisation", provider=self.name)
        text = f"*{message.subject}*\n{message.text}" if message.subject else message.text
        post(self.name, url, json={"text": text})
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
        text = f"*{message.subject}*\n{message.text}" if message.subject else message.text
        res = post(self.name, "https://slack.com/api/chat.postMessage", json={"channel": channel, "text": text},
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
