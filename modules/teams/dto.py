from typing import Optional

from pydantic import BaseModel, Field


class TeamsSettings(BaseModel):
    """The organisation's Teams setting. The webhook itself is never returned."""

    configured: bool
    webhook_masked: Optional[str] = None
    # the server really sends on Teams (TEAMS_PROVIDERS): without it a test
    # can succeed and no alert ever comes
    channel_on: bool = False


class TeamsWebhookSet(BaseModel):
    # a Workflows URL with its signature is well over 255 characters
    webhook_url: str = Field(min_length=1, max_length=2048)


class TeamsCheck(BaseModel):
    ok: bool
    error: Optional[str] = None
