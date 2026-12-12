from datetime import datetime
from typing import Any, Literal, Optional

from common.dto import CleanModel
from pydantic import ConfigDict, Field

RetentionAction = Literal["delete", "anonymise"]


class RetentionSettings(CleanModel):
    """What an organisation does with responses once they are old. No days:
    they are kept for ever."""

    model_config = ConfigDict(from_attributes=True)
    retention_days: Optional[int] = Field(default=None, ge=30, le=36500)
    retention_action: RetentionAction = "anonymise"


class RetentionRunResult(CleanModel):
    """What one run did for one organisation."""

    responses_deleted: int = 0
    responses_anonymised: int = 0
    customers_deleted: int = 0
    customers_anonymised: int = 0


class EraseRequest(CleanModel):
    # None: what the organisation's retention setting says
    mode: Optional[RetentionAction] = None


class CustomerEraseResult(RetentionRunResult):
    mode: RetentionAction


class CustomerExport(CleanModel):
    """Everything held about one customer, for a data-access request."""

    exported_at: datetime
    customer: dict[str, Any]
    responses: list[dict[str, Any]]
    form_assignments: list[dict[str, Any]]
