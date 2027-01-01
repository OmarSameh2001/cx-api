"""Working time arithmetic (E3.6): pure, no database.

A calendar says when an organisation works: its timezone, its weekend (ISO
weekdays, 1 Monday to 7 Sunday), the same hours every working day, and its
holidays. Times are added in UTC from each local working day's opening and
closing, so daylight-saving changes are counted as they happen.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Collection
from zoneinfo import ZoneInfo

UNITS = ("minutes", "hours", "days")
# the walk gives up after this many days: a calendar that never works, or an
# amount no deadline could mean
MAX_WALK_DAYS = 366 * 100


@dataclass(frozen=True)
class Calendar:
    timezone: str
    weekend_days: frozenset[int]
    work_start: time
    work_end: time
    holidays: frozenset[date]


def is_working_day(calendar: Calendar, day: date) -> bool:
    return day.isoweekday() not in calendar.weekend_days and day not in calendar.holidays


def business_minutes(calendar: Calendar, amount: int, unit: str) -> int:
    """The amount as working minutes. A "days" is one working day long."""
    if unit == "minutes":
        return amount
    if unit == "hours":
        return amount * 60
    if unit == "days":
        start, end = calendar.work_start, calendar.work_end
        return amount * ((end.hour - start.hour) * 60 + end.minute - start.minute)
    raise ValueError(f"unknown unit {unit!r}: one of {', '.join(UNITS)}")


def add_business_minutes(calendar: Calendar, start: datetime, minutes: int) -> datetime:
    """The moment (UTC) `minutes` of working time after `start`. A start outside
    working hours counts from the next opening; time that runs out exactly at
    closing ends at that closing. ValueError when it can't be reached."""
    return add_working_time(calendar, start, timedelta(minutes=minutes))


def add_working_time(calendar: Calendar, start: datetime, amount: timedelta) -> datetime:
    """add_business_minutes for any length of working time."""
    if start.tzinfo is None:
        raise ValueError("start must be timezone-aware")
    if amount < timedelta(0):
        raise ValueError("working time can't be negative")
    zone = ZoneInfo(calendar.timezone)
    try:
        remaining = amount
        start = start.astimezone(timezone.utc)
        day = start.astimezone(zone).date()
        for _ in range(MAX_WALK_DAYS):
            if is_working_day(calendar, day):
                opening = datetime.combine(day, calendar.work_start, zone).astimezone(timezone.utc)
                closing = datetime.combine(day, calendar.work_end, zone).astimezone(timezone.utc)
                begin = max(start, opening)
                if begin < closing:
                    if remaining <= closing - begin:
                        return begin + remaining
                    remaining -= closing - begin
            day += timedelta(days=1)
    except OverflowError as exc:
        raise ValueError("the working time runs past the last date there is") from exc
    raise ValueError(f"the calendar doesn't hold that much working time within {MAX_WALK_DAYS} days")


def working_time_between(calendar: Calendar, start: datetime, end: datetime) -> timedelta:
    """The working time that passes from `start` to `end`; none when `end` is
    earlier."""
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("start and end must be timezone-aware")
    zone = ZoneInfo(calendar.timezone)
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    day, last = start.astimezone(zone).date(), end.astimezone(zone).date()
    passed = timedelta(0)
    while day <= last:
        if is_working_day(calendar, day):
            opening = datetime.combine(day, calendar.work_start, zone).astimezone(timezone.utc)
            closing = datetime.combine(day, calendar.work_end, zone).astimezone(timezone.utc)
            passed += max(min(end, closing) - max(start, opening), timedelta(0))
        day += timedelta(days=1)
    return passed


def add_business_time(calendar: Calendar, start: datetime, amount: int, unit: str) -> datetime:
    """add_business_minutes for an amount of "minutes", "hours" or "days"."""
    return add_business_minutes(calendar, start, business_minutes(calendar, amount, unit))


def working_days_between(
    start: date, end: date, *, weekend: Collection[int], holidays: Collection[date]
) -> int:
    """Working days from `start` to `end`, both included; 0 when `end` is
    earlier. Counted by whole weeks, so the span's length doesn't matter."""
    if end < start:
        return 0
    off = set(weekend)
    first = start.weekday()  # 0 is Monday

    def works(offset: int) -> bool:
        return (first + offset) % 7 + 1 not in off

    weeks, rest = divmod((end - start).days + 1, 7)
    count = weeks * sum(map(works, range(7))) + sum(map(works, range(rest)))
    lost = {h for h in holidays if start <= h <= end and h.isoweekday() not in off}
    return count - len(lost)
