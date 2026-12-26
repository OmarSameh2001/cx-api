"""E3.6: working time arithmetic. January 2027: the 3rd is a Sunday, the 7th a
Thursday, the 8th and 9th a Friday and Saturday."""

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from common.services import business_time as bt

FRI_SAT = frozenset({5, 6})


def calendar(zone="Africa/Cairo", weekend=FRI_SAT, start=time(9), end=time(17), holidays=()):
    return bt.Calendar(zone, frozenset(weekend), start, end, frozenset(date.fromisoformat(h) for h in holidays))


CAIRO = calendar()
HOLIDAY = calendar(holidays=["2027-01-07"])
RIYADH = calendar("Asia/Riyadh", start=time(8, 30), end=time(17, 30))


def at(value: str, cal: bt.Calendar) -> datetime:
    """A local time of the calendar, or an exact one when it says its offset."""
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=ZoneInfo(cal.timezone))


CASES = [
    ("inside a day", CAIRO, "2027-01-03 10:00", 2, "hours", "2027-01-03 12:00"),
    ("over the evening", CAIRO, "2027-01-03 16:00", 2, "hours", "2027-01-04 10:00"),
    ("over the weekend", CAIRO, "2027-01-07 16:00", 2, "hours", "2027-01-10 10:00"),
    ("over a holiday", HOLIDAY, "2027-01-06 16:00", 2, "hours", "2027-01-10 10:00"),
    ("started on the weekend", CAIRO, "2027-01-08 12:00", 1, "hours", "2027-01-10 10:00"),
    ("started before opening", CAIRO, "2027-01-03 06:00", 30, "minutes", "2027-01-03 09:30"),
    ("started after closing", CAIRO, "2027-01-03 21:00", 30, "minutes", "2027-01-04 09:30"),
    ("started at closing", CAIRO, "2027-01-03 17:00", 1, "minutes", "2027-01-04 09:01"),
    ("started on a holiday", HOLIDAY, "2027-01-07 10:00", 1, "hours", "2027-01-10 10:00"),
    ("ends exactly at closing", CAIRO, "2027-01-03 16:00", 1, "hours", "2027-01-03 17:00"),
    ("a whole day ends at closing", CAIRO, "2027-01-03 09:00", 1, "days", "2027-01-03 17:00"),
    ("a day from the middle", CAIRO, "2027-01-03 13:00", 1, "days", "2027-01-04 13:00"),
    ("days over the weekend", CAIRO, "2027-01-06 09:00", 3, "days", "2027-01-10 17:00"),
    ("minutes over closing", CAIRO, "2027-01-03 16:59", 2, "minutes", "2027-01-04 09:01"),
    ("nothing to add inside", CAIRO, "2027-01-03 10:00", 0, "minutes", "2027-01-03 10:00"),
    ("nothing to add outside", CAIRO, "2027-01-08 10:00", 0, "hours", "2027-01-10 09:00"),
    ("a long span", CAIRO, "2027-01-03 09:00", 260, "days", "2027-12-30 17:00"),
    ("a year end", calendar(holidays=["2027-01-03"]), "2026-12-31 16:00", 2, "hours", "2027-01-04 10:00"),
    ("seconds in the start", CAIRO, "2027-01-03 16:59:30", 1, "minutes", "2027-01-04 09:00:30"),
    ("another zone's start", CAIRO, "2027-01-03T07:00:00+00:00", 1, "hours", "2027-01-03 10:00"),
    ("Riyadh", RIYADH, "2027-01-07 17:00", 1, "hours", "2027-01-10 09:00"),
    ("Riyadh in UTC", RIYADH, "2027-01-03T00:00:00+00:00", 1, "days", "2027-01-03T14:30:00+00:00"),
    ("Cairo's clocks go forward", CAIRO, "2027-04-29T14:00:00+00:00", 2, "hours", "2027-05-02T07:00:00+00:00"),
    ("Cairo's clocks go back", CAIRO, "2027-10-28T13:00:00+00:00", 2, "hours", "2027-10-31T08:00:00+00:00"),
    # 30 April 2027 has no 00:00 to 01:00 in Cairo: that day is an hour short
    ("an hour the clocks skip", calendar(weekend=(), start=time(0), end=time(23)),
     "2027-04-29 22:00", 24, "hours", "2027-05-01 01:00"),
]


@pytest.mark.parametrize("name,cal,start,amount,unit,expected", CASES, ids=[c[0] for c in CASES])
def test_add_business_time(name, cal, start, amount, unit, expected):
    result = bt.add_business_time(cal, at(start, cal), amount, unit)
    assert result.utcoffset() == timedelta(0)
    assert result == at(expected, cal)


def test_amounts_as_working_minutes():
    assert bt.business_minutes(CAIRO, 90, "minutes") == 90
    assert bt.business_minutes(CAIRO, 3, "hours") == 180
    assert bt.business_minutes(RIYADH, 2, "days") == 2 * 9 * 60
    with pytest.raises(ValueError, match="unknown unit"):
        bt.business_minutes(CAIRO, 1, "weeks")


def test_part_of_the_way():
    start = at("2027-01-07 13:00", CAIRO)
    half = bt.business_minutes(CAIRO, 1, "days") // 2
    assert bt.add_business_minutes(CAIRO, start, half) == at("2027-01-07 17:00", CAIRO)


@pytest.mark.parametrize("cal,start,minutes", [
    (calendar(weekend=range(1, 8)), datetime(2027, 1, 1, tzinfo=timezone.utc), 1),
    (CAIRO, datetime(2027, 1, 1, tzinfo=timezone.utc), 10**12),
    (CAIRO, datetime(9999, 12, 30, tzinfo=timezone.utc), 10_000),
    (CAIRO, datetime(2027, 1, 1), 1),
    (CAIRO, datetime(2027, 1, 1, tzinfo=timezone.utc), -1),
])
def test_what_cannot_be_reached_is_a_value_error(cal, start, minutes):
    with pytest.raises(ValueError):
        bt.add_business_minutes(cal, start, minutes)


def test_is_working_day():
    assert bt.is_working_day(HOLIDAY, date(2027, 1, 6))
    assert not bt.is_working_day(HOLIDAY, date(2027, 1, 7))  # a holiday
    assert not bt.is_working_day(HOLIDAY, date(2027, 1, 8))  # the weekend


def test_working_days_between_matches_counting_them():
    holidays = [date(2027, 1, d) for d in (5, 7, 8, 8, 20)]
    for weekend in ((), (5, 6), (7,), tuple(range(1, 8))):
        cal = bt.Calendar("UTC", frozenset(weekend), time(9), time(17), frozenset(holidays))
        for offset in range(-3, 30):
            for first in (date(2027, 1, 1), date(2027, 1, 7)):
                end = first + timedelta(days=offset)
                slow = sum(bt.is_working_day(cal, first + timedelta(days=i)) for i in range(offset + 1))
                assert bt.working_days_between(first, end, weekend=weekend, holidays=holidays) == slow


def test_working_days_between_every_date_there_is():
    assert bt.working_days_between(date.min, date.max, weekend=(5, 6), holidays=[date.max]) == 2608614
    assert date.max.isoweekday() == 5  # so that holiday was on the weekend
