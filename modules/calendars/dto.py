import datetime as dt
import re
from typing import Annotated, Any, Optional

from pydantic import BeforeValidator, Field
from pydantic_core import PydanticKnownError

from common.dto import CleanModel

# to the minute: "09:00"
Clock = Annotated[str, Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")]
# ISO: 1 Monday to 7 Sunday. Strict: true would be read as 1
Weekday = Annotated[int, Field(strict=True, ge=1, le=7)]


def _written_day(value: Any) -> Any:
    """Only "YYYY-MM-DD": a number would be read as seconds since 1970. (A date
    itself is what the reply holds; JSON has none.)"""
    if isinstance(value, dt.date) or (isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)):
        return value
    raise PydanticKnownError("date_parsing", {"error": "not a date in that format"})


class Holiday(CleanModel):
    date: Annotated[dt.date, BeforeValidator(_written_day)]
    name: str = Field(default="", max_length=120)


class CalendarSet(CleanModel):
    """The whole calendar: nothing is kept from the one before."""

    timezone: str = Field(min_length=1, max_length=64)
    weekend_days: list[Weekday] = Field(max_length=6)
    work_start: Clock
    work_end: Clock
    holidays: list[Holiday] = Field(max_length=500)


class CalendarRead(CalendarSet):
    is_default: bool = False  # nothing saved yet
    unit_id: Optional[int] = None  # whose was asked for; null: the organisation's
    inherited: bool = False  # the unit has none of its own: this is the organisation's


class CalendarUnit(CleanModel):
    """A unit that has its own calendar."""

    id: int
    name: str
