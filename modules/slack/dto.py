from typing import Optional

from pydantic import BaseModel, Field


class SlackSettings(BaseModel):
    """The organisation's Slack setting. The webhook itself is never returned."""

    configured: bool
    webhook_masked: Optional[str] = None
    # the server really sends on Slack (SLACK_PROVIDERS): without it a test
    # can succeed and no alert ever comes
    channel_on: bool = False


class SlackWebhookSet(BaseModel):
    webhook_url: str = Field(min_length=1, max_length=512)


class SlackCheck(BaseModel):
    ok: bool
    error: Optional[str] = None
