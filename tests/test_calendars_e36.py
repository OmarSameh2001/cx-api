"""E3.6 business calendar: one per organisation, read by every employee,
replaced by its admins only, and never another organisation's."""

from datetime import date, time
from types import SimpleNamespace

import pytest

from modules.audit.model import AuditEvent
from modules.calendars import repository as repo
from modules.calendars import service
from modules.calendars.model import BusinessCalendar
from modules.organisations.model import Organisation
from tests.conftest import employee_token

ADMIN = employee_token(id=1, organisation_id=10, is_admin=True)
STAFF = employee_token(id=2, organisation_id=10, permissions=["customers:read"])
PLATFORM = employee_token(id=3, organisation_id=10, is_platform_admin=True)
OTHER_ADMIN = employee_token(id=4, organisation_id=99, is_admin=True)

BODY = {
    "timezone": "Asia/Riyadh",
    "weekend_days": [6, 5],
    "work_start": "08:30",
    "work_end": "16:00",
    "holidays": [{"date": "2027-09-23", "name": "National Day"}, {"date": "2027-02-22"}],
}
DEFAULT = {
    "timezone": "Africa/Cairo", "weekend_days": [5, 6], "work_start": "09:00", "work_end": "17:00",
    "holidays": [], "is_default": True, "unit_id": None, "inherited": False,
}


@pytest.fixture
def rows(monkeypatch):
    saved: dict[int, BusinessCalendar] = {}
    orgs = {10: Organisation(id=10, name="Acme"), 99: Organisation(id=99, name="Other")}
    monkeypatch.setattr(repo, "get_organisation", lambda db, organisation_id: orgs.get(organisation_id))
    monkeypatch.setattr(repo, "get", lambda db, organisation_id: saved.get(organisation_id))
    monkeypatch.setattr(repo, "save", lambda db, *, organisation_id, values: saved.__setitem__(
        organisation_id, BusinessCalendar(organisation_id=organisation_id, **values)))
    return saved


def _audits(db):
    return [e for e in db.added if isinstance(e, AuditEvent) and e.action == "organisation.calendar_changed"]


def test_the_defaults_until_one_is_saved(client, rows):
    r = client.get("/business-calendar", headers=STAFF)
    assert r.status_code == 200 and r.json() == DEFAULT


def test_signing_in_is_needed(client, rows):
    assert client.get("/business-calendar").status_code == 401
    assert client.put("/business-calendar", json=BODY).status_code == 401


def test_only_an_admin_changes_it(client, db, rows):
    r = client.put("/business-calendar", json=BODY, headers=STAFF)
    assert r.status_code == 403 and r.json()["error"] == "calendars.admin_only"
    ar = client.put("/business-calendar", json=BODY, headers={**STAFF, "Accept-Language": "ar"})
    assert "مسؤول المؤسسة" in ar.json()["detail"]
    assert not rows and not db.commits
    assert client.put("/business-calendar", json=BODY, headers=PLATFORM).status_code == 200


def test_it_is_replaced_whole_sorted_and_audited(client, db, rows):
    r = client.put("/business-calendar", json=BODY, headers=ADMIN)
    assert r.status_code == 200
    assert r.json() == {
        **BODY, "weekend_days": [5, 6], "is_default": False, "unit_id": None, "inherited": False,
        "holidays": [{"date": "2027-02-22", "name": ""}, {"date": "2027-09-23", "name": "National Day"}],
    }
    assert client.get("/business-calendar", headers=STAFF).json() == r.json()
    assert db.commits == 1
    [entry] = _audits(db)
    assert entry.organisation_id == 10 and entry.data["holidays"] == 2
    assert "National Day" not in str(entry.data)

    client.put("/business-calendar", json={**BODY, "holidays": [], "weekend_days": []}, headers=ADMIN)
    assert (rows[10].holidays, rows[10].weekend_days) == ([], [])


@pytest.mark.parametrize("change", [
    {"timezone": "Mars/Olympus"},
    {"timezone": "africa/cairo"},
    {"timezone": "../etc/passwd"},
    {"weekend_days": [0]},
    {"weekend_days": [8]},
    {"weekend_days": [5, 5]},
    {"weekend_days": [True]},  # not Monday
    {"weekend_days": ["5"]},
    {"weekend_days": [5.0]},
    {"weekend_days": [1, 2, 3, 4, 5, 6, 7]},
    {"work_start": "9:00"},
    {"work_start": "09:00:00"},
    {"work_end": "24:00"},
    {"work_start": 9},
    {"work_start": 32400},
    {"work_end": 17.5},
    {"work_end": True},
    {"work_start": "16:00"},
    {"work_start": "17:00"},
    {"holidays": [{"date": "2027-02-30"}]},
    {"holidays": [{"date": 86400}]},  # not 1970-01-02
    {"holidays": [{"date": 86400.0}]},
    {"holidays": [{"date": "86400"}]},
    {"holidays": [{"date": True}]},
    {"holidays": [{"date": None}]},
    {"holidays": [{"date": "2027-01-07T00:00:00"}]},
    {"holidays": [{"date": "20270107"}]},
    {"holidays": [{"date": "2027-01-07\n"}]},
    {"holidays": [{"date": " 2027-01-07"}]},
    {"holidays": [{"date": "2027-01-07"}, {"date": "2027-01-07", "name": "again"}]},
    {"holidays": [{"date": "2027-01-07", "name": "x" * 121}]},
    {"holidays": [{"date": f"{2000 + i // 28}-01-{i % 28 + 1:02}"} for i in range(501)]},
    {"holidays": [{"date": "2027-01-07", "name": "a\u0000b"}]},
    {"holidays": None},
])
def test_what_is_refused(client, db, rows, change):
    r = client.put("/business-calendar", json={**BODY, **change}, headers=ADMIN)
    assert r.status_code == 422, r.text
    assert not rows and not db.commits and not _audits(db)


def test_each_organisation_reads_and_writes_only_its_own(client, db, rows):
    client.put("/business-calendar", json=BODY, headers=ADMIN)
    assert client.get("/business-calendar", headers=OTHER_ADMIN).json() == DEFAULT

    # an organisation named by the client is ignored
    client.put("/business-calendar?organisation_id=10", json={**BODY, "timezone": "UTC", "organisation_id": 10},
               headers=OTHER_ADMIN)
    assert (rows[10].timezone, rows[99].timezone) == ("Asia/Riyadh", "UTC")
    assert [e.organisation_id for e in _audits(db)] == [10, 99]


def test_what_the_deadlines_and_rules_get(rows):
    assert service.for_organisation(None, 10).timezone == "Africa/Cairo"
    rows[10] = BusinessCalendar(
        organisation_id=10, timezone="UTC", weekend_days=[7, 6], work_start=time(8), work_end=time(12),
        holidays=[{"date": "2027-01-07", "name": "Christmas"}],
    )
    calendar = service.for_organisation(None, 10)
    assert calendar.weekend_days == {6, 7} and calendar.holidays == {date(2027, 1, 7)}
    assert service.rule_data(calendar) == {"weekend": [6, 7], "holidays": ["2027-01-07"]}
    assert service.for_organisation(None, 99).timezone == "Africa/Cairo"


def test_the_queries_are_scoped_to_the_organisation():
    seen = []
    repo.get(SimpleNamespace(scalar=seen.append), 10)
    repo.save(SimpleNamespace(execute=seen.append), organisation_id=10, values={"timezone": "UTC"})
    from sqlalchemy.dialects import postgresql

    read, write = (str(s.compile(dialect=postgresql.dialect())) for s in seen)
    assert "business_calendars.organisation_id = " in read
    assert "business_calendars.unit_id IS NULL" in read
    assert "ON CONFLICT (organisation_id) WHERE unit_id IS NULL DO UPDATE" in write.replace("business_calendars.", "")
    assert "updated_at = now()" in write
