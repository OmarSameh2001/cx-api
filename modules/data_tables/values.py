"""What a row may hold, by column type, as it is stored.

Strict: no conversion from another type. An empty value (null or "") is no
value, and no key is stored for it. Dates and times are stored in one fixed
width, so their text sorts in time order.
"""

import math
import re
from datetime import date, datetime, timezone
from typing import Any

from common.dto import is_clean_text

# the longest answer a form takes (forms.dto.MAX_LONG_TEXT_LENGTH), so that a
# workflow can store any. An Excel cell holds 32,767
MAX_TEXT = 20_000
# as far as a number stays exact in a browser
MAX_NUMBER = 1e15
# the largest row id there can be
MAX_ID = 2_147_483_647

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})")
_ID = re.compile(r"[0-9]{1,10}")
_NUMBER = re.compile(r"-?\d+(\.\d+)?([eE][+-]?\d+)?")


class Invalid(ValueError):
    """`kind` says what was expected: text, text_too_long, number, ..."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


def is_empty(value: Any) -> bool:
    return value is None or value == ""


def _datetime(value: str) -> str:
    moment = datetime.fromisoformat(value).astimezone(timezone.utc)
    return moment.replace(tzinfo=None).isoformat(timespec="microseconds") + "Z"


def stored(column_type: str, value: Any) -> Any:
    """A JSON value as it is stored. Raises Invalid."""
    if column_type == "text":
        if isinstance(value, str) and is_clean_text(value):
            if len(value) > MAX_TEXT:
                raise Invalid("text_too_long")
            return value
    elif column_type == "number":
        # bool is an int to Python, not a number here
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if abs(value) <= MAX_NUMBER and not math.isnan(value):
                return value
    elif column_type == "boolean":
        if isinstance(value, bool):
            return value
    elif column_type == "link":
        # the linked row's id. Whether there is such a row is the service's question
        if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= MAX_ID:
            return value
    elif isinstance(value, str):
        try:
            if column_type == "date" and _DATE.fullmatch(value):
                return date.fromisoformat(value).isoformat()
            if column_type == "datetime" and _DATETIME.fullmatch(value):
                return _datetime(value)
        except (ValueError, OverflowError):
            pass
    raise Invalid(column_type)


def from_text(column_type: str, text: str) -> Any:
    """A value written as text (a filter's, a cell's), as it is stored. Raises Invalid."""
    value: Any = text
    if column_type == "number":
        if not _NUMBER.fullmatch(text) or len(text) > 40:
            raise Invalid(column_type)
        value = float(text) if any(c in text for c in ".eE") else int(text)
    elif column_type == "link":
        if not _ID.fullmatch(text):
            raise Invalid(column_type)
        value = int(text)
    elif column_type == "boolean":
        value = {"true": True, "false": False}.get(text, text)
    return stored(column_type, value)
