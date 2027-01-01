"""E4.2a: a unit may have its own business calendar. One without goes by the
organisation's, not its parent's; another's unit reads like none; and a
workflow's deadline, its resume, its messages and working_days_between all go
by the calendar of the response's unit, never an anonymous sender's."""

from datetime import date, time
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

import db as database
from modules.audit.model import AuditEvent
from modules.calendars import repository as repo
from modules.calendars.model import BusinessCalendar
from modules.organisations.model import Organisation
from modules.units import repository as units_repo
from modules.units.model import Unit
from modules.workflows.model import WorkflowInstance
from modules.workflows.steps import Step, step_at
from tests.conftest import employee_token
from tests.test_calendars_e36 import BODY
from tests.test_workflow_deadlines_e36 import at, times, within
from tests.test_workflow_tasks_e35 import (  # noqa: F401  (office is a fixture)
    approval, asks, call, make_anonymous, office, someone, start, tasks,
)
from tests.workflow_world import ORG, OTHER, world  # noqa: F401  (a fixture)

ADMIN = employee_token(id=1, organisation_id=ORG, is_admin=True)
PLATFORM = employee_token(id=3, organisation_id=ORG, is_platform_admin=True)
MEMBER = employee_token(id=2, organisation_id=ORG, unit_id=40, assigned_unit_ids=[50])
OTHER_ADMIN = employee_token(id=4, organisation_id=OTHER, is_admin=True)
URL = "/business-calendar"


@pytest.fixture
def rows(monkeypatch):
    """By (organisation, unit); unit None is the organisation's own."""
    saved: dict[tuple, BusinessCalendar] = {}
    orgs = {ORG: Organisation(id=ORG, name="Acme"), OTHER: Organisation(id=OTHER, name="Other")}
    # 45 is under 40: it takes the organisation's calendar all the same
    units = {
        40: Unit(id=40, organisation_id=ORG, name="Engineering"),
        45: Unit(id=45, organisation_id=ORG, name="Platform", parent_unit_id=40),
        60: Unit(id=60, organisation_id=OTHER, name="Theirs"),
    }

    def save(db, *, organisation_id, values, unit_id=None):
        saved[organisation_id, unit_id] = BusinessCalendar(organisation_id=organisation_id, unit_id=unit_id, **values)

    monkeypatch.setattr(repo, "get_organisation", lambda db, organisation_id: orgs.get(organisation_id))
    monkeypatch.setattr(repo, "get", lambda db, organisation_id: saved.get((organisation_id, None)))
    monkeypatch.setattr(repo, "get_for_unit", lambda db, organisation_id, unit_id: saved.get((organisation_id, unit_id)))
    monkeypatch.setattr(repo, "save", save)
    monkeypatch.setattr(repo, "remove", lambda db, organisation_id, unit_id: saved.pop((organisation_id, unit_id), None)
                        is not None)
    monkeypatch.setattr(repo, "units_with_their_own", lambda db, organisation_id: [
        (unit_id, units[unit_id].name) for org, unit_id in saved if org == organisation_id and unit_id is not None
    ])
    monkeypatch.setattr(units_repo, "get_unit", lambda db, unit_id: units.get(unit_id))
    return saved


def audits(db):
    return [e for e in db.added if isinstance(e, AuditEvent) and "calendar" in e.action]


def read(client, headers, unit=None):
    return client.get(URL, headers=headers, params={} if unit is None else {"unit_id": unit})


def test_a_unit_without_its_own_takes_the_organisations_not_its_parents(client, rows):
    client.put(URL, json={**BODY, "timezone": "UTC"}, headers=ADMIN)
    client.put(f"{URL}?unit_id=40", json=BODY, headers=ADMIN)
    child = read(client, ADMIN, 45).json()
    assert (child["timezone"], child["inherited"], child["unit_id"], child["is_default"]) == ("UTC", True, 45, False)
    own = read(client, ADMIN, 40).json()
    assert (own["timezone"], own["inherited"], own["unit_id"]) == ("Asia/Riyadh", False, 40)
    whole = read(client, ADMIN).json()
    assert (whole["timezone"], whole["inherited"], whole["unit_id"]) == ("UTC", False, None)


def test_an_inherited_default_says_both(client, rows):
    got = read(client, ADMIN, 40).json()
    assert got["is_default"] is True and got["inherited"] is True


def test_who_reads_which_unit(client, rows):
    assert read(client, MEMBER, 40).status_code == 200
    assert read(client, PLATFORM, 45).status_code == 200
    # another of the organisation's, an assigned one, another organisation's and
    # none at all read the same
    refusals = [read(client, MEMBER, 45), read(client, MEMBER, 50), read(client, MEMBER, 60), read(client, MEMBER, 999),
                read(client, ADMIN, 60), read(client, ADMIN, 999), read(client, OTHER_ADMIN, 40)]
    assert {(r.status_code, r.json()["error"], r.json()["detail"]) for r in refusals} == {
        (404, "units.not_found", refusals[0].json()["detail"])
    }
    assert read(client, MEMBER, 0).status_code == 422


def test_only_an_admin_writes_removes_or_lists(client, db, rows):
    for r in (
        client.put(f"{URL}?unit_id=40", json=BODY, headers=MEMBER),
        client.delete(f"{URL}?unit_id=40", headers=MEMBER),
        client.get(f"{URL}/units", headers=MEMBER),
    ):
        assert r.status_code == 403 and r.json()["error"] == "calendars.admin_only"
    assert client.delete(f"{URL}?unit_id=40").status_code == 401
    assert client.get(f"{URL}/units").status_code == 401
    assert client.delete(URL, headers=ADMIN).status_code == 422  # never the organisation's
    assert not rows and not db.commits


def test_another_organisations_unit_is_not_found_to_write_or_remove(client, db, rows):
    client.put(f"{URL}?unit_id=40", json=BODY, headers=ADMIN)
    db.added.clear()
    for r in (
        client.put(f"{URL}?unit_id=40", json={**BODY, "timezone": "UTC"}, headers=OTHER_ADMIN),
        client.delete(f"{URL}?unit_id=40", headers=OTHER_ADMIN),
        client.put(f"{URL}?unit_id=999", json=BODY, headers=ADMIN),
    ):
        assert r.status_code == 404 and r.json()["error"] == "units.not_found"
    assert list(rows) == [(ORG, 40)] and rows[ORG, 40].timezone == "Asia/Riyadh" and not audits(db)
    assert client.get(f"{URL}/units", headers=OTHER_ADMIN).json() == []


def test_giving_and_removing_are_audited_against_the_unit(client, db, rows):
    client.put(f"{URL}?unit_id=40", json=BODY, headers=ADMIN)
    assert client.get(f"{URL}/units", headers=ADMIN).json() == [{"id": 40, "name": "Engineering"}]
    back = client.delete(f"{URL}?unit_id=40", headers=ADMIN)
    assert back.status_code == 200 and back.json()["inherited"] is True and back.json()["unit_id"] == 40
    changed, removed = audits(db)
    assert (changed.action, changed.entity_type, changed.entity_id, changed.organisation_id) == (
        "unit.calendar_changed", "unit", 40, ORG)
    assert (removed.action, removed.entity_type, removed.entity_id, removed.organisation_id) == (
        "unit.calendar_removed", "unit", 40, ORG)
    assert changed.data["holidays"] == 2 and "National Day" not in str(changed.data)
    assert db.commits == 2
    # it has none now: nothing more is written
    assert client.delete(f"{URL}?unit_id=40", headers=ADMIN).status_code == 200
    assert db.commits == 2 and len(audits(db)) == 2


def test_the_queries_name_the_organisation_and_the_unit():
    seen = []

    def run(statement):
        seen.append(statement)
        return SimpleNamespace(rowcount=0) if statement.is_delete else []

    session = SimpleNamespace(scalar=seen.append, execute=run)
    repo.get_for_unit(session, ORG, 40)
    repo.save(session, organisation_id=ORG, unit_id=40, values={"timezone": "UTC"})
    assert repo.remove(session, ORG, 40) is False
    repo.units_with_their_own(session, ORG)
    got, saved, removed, listed = (
        str(s.compile(dialect=postgresql.dialect())).replace("business_calendars.unit_id IS NOT NULL", "unit_id IS NOT NULL")
        for s in seen
    )
    for sql in (got, removed):
        assert "business_calendars.organisation_id = " in sql and "business_calendars.unit_id = " in sql
    assert "ON CONFLICT (unit_id) WHERE unit_id IS NOT NULL DO UPDATE" in saved
    assert "business_calendars.organisation_id = " in listed and "units.organisation_id = " in listed


# --- in a workflow. 24 December 2026 is a Thursday, and it is 11:00 in Cairo ---


def calendar(unit_id, *, weekend, timezone="Africa/Cairo", holidays=()):
    return BusinessCalendar(
        organisation_id=ORG, unit_id=unit_id, timezone=timezone, weekend_days=weekend, work_start=time(9),
        work_end=time(17), holidays=[{"date": d, "name": ""} for d in holidays],
    )


BUSINESS = within(clock="business", remind=None)  # 8 working hours


def test_the_deadline_goes_by_the_responses_unit(office):  # noqa: F811
    # 40, the requester's, works Saturdays, and is on Riyadh's time
    office.add([calendar(None, weekend=[5, 6]), calendar(40, weekend=[5], timezone="Asia/Riyadh"),
                calendar(50, weekend=[1, 2, 3, 4, 7])])
    [task] = start(office, asks(approval(deadline=BUSINESS)))
    # noon in Riyadh: five hours today, three on Saturday
    assert times(task)[0] == at(26, 9)
    assert office.told[0].params["due"] == "2026-12-26 12:00"


def test_the_subjects_unit_comes_first(office):  # noqa: F811
    office.add([calendar(40, weekend=[5]), calendar(50, weekend=[5, 6], holidays=["2026-12-27"])])
    office.submission.subject_unit_id = 50
    [task] = start(office, asks(approval(deadline=BUSINESS)))
    assert times(task)[0] == at(28, 9)


def test_a_unit_without_its_own_takes_the_organisations_in_a_workflow(office):  # noqa: F811
    office.add([calendar(None, weekend=[5, 6], holidays=["2026-12-27"]), calendar(50, weekend=[5])])
    [task] = start(office, asks(approval(deadline=BUSINESS)))
    assert times(task)[0] == at(28, 9)


def test_an_anonymous_sender_never_lends_their_units_calendar(office):  # noqa: F811
    office.add([calendar(40, weekend=[5])])
    make_anonymous(office)
    # somebody by name: an anonymous response has no manager or unit head to ask
    [task] = start(office, asks(approval(someone(3), deadline=BUSINESS)))
    assert times(task)[0] == at(27, 9)


def test_resume_and_working_days_go_by_the_same_calendar(office):  # noqa: F811
    office.add([calendar(40, weekend=[5], holidays=["2026-12-27"])])
    [task] = start(office, asks(approval(deadline=BUSINESS)))
    assert times(task)[0] == at(26, 9)
    for moment, what in ((at(24, 13), "pause"), (at(26, 7), "resume")):
        office.now = moment
        assert call(office, 3, "POST", f"/{task.id}/{what}", {}).status_code == 200
    # the two hours left of Thursday stood still, and no more: Friday is off
    assert times(tasks(office)[0])[0] == at(26, 11)


def test_rules_and_the_step_agree_on_the_calendar(office):  # noqa: F811
    office.add([calendar(40, weekend=[5], holidays=["2026-12-27"])])
    start(office, asks(approval(deadline=BUSINESS)))
    with database.SystemSession() as db:
        step = step_at(db, db.get(WorkflowInstance, 1), "ask")
        assert step.data["calendar"] == {"weekend": [5], "holidays": ["2026-12-27"]}
        assert step.calendar.weekend_days == {5} and step.calendar.holidays == {date(2026, 12, 27)}
        assert step.value({"working_days_between": ["2026-12-26", "2026-12-28"]}) == 2


def test_without_a_response_the_organisations_holds_and_nothing_fails(office):  # noqa: F811
    office.add([calendar(None, weekend=[6, 7]), calendar(40, weekend=[5])])
    with database.SystemSession() as db:
        for submission_id in (None, 12345):
            instance = SimpleNamespace(organisation_id=ORG, submission_id=submission_id)
            assert Step(db, instance, None).calendar.weekend_days == {6, 7}
