"""E4.8: the charts chosen for a form's results, and its ready-made dashboard.
E4.9: links, files, schedules and snapshots of dashboards. What needs real rows
(two people's snapshots, attacks between organisations) is in
cx-front/e2e/dashboards-e48-e49-curl.sh."""

import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from common.services import signing
from config import DashboardsEnv, FormsEnv
from modules.audit.model import AuditEvent
from modules.auth import service as auth
from modules.dashboards import links, render as renderer, repository, schedules, service, sharing, snapshots
from modules.dashboards.model import DashboardSchedule, DashboardShare, DashboardSnapshot
from modules.forms import repository as forms_repository
from modules.forms import service as forms_service
from modules.results import charts, service as results
from modules.subscriptions import policy
from tests.conftest import republish
from tests.test_dashboards_e38 import (  # noqa: F401  (world is a fixture)
    ADMIN, ALL, AUTHOR, MINE, OTHER_ADMIN, REVIEWER, create, error_of, q, who, widget, world,
)
from tests.test_rls import render

URL = "/results/forms/7/charts"


# --- the charts of a form's results (T4.8.1, T4.8.2) ------------------------------------------


@pytest.fixture
def form(world, monkeypatch):
    monkeypatch.setattr(forms_repository, "lock_form", lambda db, form_id: None)
    monkeypatch.setattr(results, "filter_options", lambda db, **_: SimpleNamespace(employees=[]))
    return world.forms[7]


def put(client, token=ADMIN, etag=None, url=URL, **choices):
    etag = etag or client.get(url, headers=token).json().get("etag", "x")
    return client.put(url, headers={**token, "If-Match": etag}, json=choices)


def told(client, token=ADMIN):
    read = client.get(URL, headers=token).json()
    return {one["key"]: one["charts"] for one in read["questions"]}


def test_every_question_has_its_usual_charts_until_somebody_chooses(client, form):
    read = client.get(URL, headers=ADMIN).json()
    by_key = {one["key"]: one for one in read["questions"]}
    assert all(one["charts"] == one["usual"] for one in read["questions"])
    assert "pie" in by_key["one7"]["kinds"] and "pie" not in by_key["many7"]["kinds"]
    assert by_key["one7"]["usual"] == ["bar", "answers"]
    assert charts.chosen_for(form) == {}


def test_what_is_chosen_is_kept_and_a_new_version_keeps_it(client, form, db):
    res = put(client, questions={"one7": ["pie", "table", "pie"], "many7": []})
    assert res.status_code == 200, res.text
    assert told(client)["one7"] == ["pie", "table"] and told(client)["many7"] == []
    republish(form)
    assert told(client)["one7"] == ["pie", "table"]
    [entry] = [e for e in db.added if isinstance(e, AuditEvent) and e.action == "form.charts_chosen"]
    assert entry.data["questions"] == 2
    # a question this version doesn't ask keeps its choice for one that does
    form.chart_choices = {"questions": {"gone": ["bar"]}, "hidden_sections": []}
    assert put(client, questions={"one7": ["bar"]}).status_code == 200
    assert form.chart_choices["questions"] == {"gone": ["bar"], "one7": ["bar"]}


def test_a_copy_of_the_form_takes_the_choices():
    assert "chart_choices" in forms_service._COPIED_FORM_ATTRS


def test_a_kind_the_question_cannot_have_any_more_falls_back(client, form):
    form.chart_choices = {"questions": {"many7": ["pie"]}, "hidden_sections": []}
    assert told(client)["many7"] == ["bar"]


@pytest.mark.parametrize("bad", [
    {"questions": {"many7": ["pie"]}}, {"questions": {"nothing": ["bar"]}}, {"questions": {"one7": ["line"]}},
    {"hidden_sections": [999]}, {"more": 1},
])
def test_what_the_form_does_not_have_is_refused(client, form, bad):
    assert put(client, **bad).status_code == 422
    assert form.chart_choices is None


def test_only_who_manages_the_form_and_sees_its_results_chooses(client, form):
    assert client.get(URL, headers=REVIEWER).json()["can_edit"] is False
    assert error_of(put(client, REVIEWER)) == (403, "results.charts_denied")
    assert put(client, AUTHOR).status_code == 200
    manager = who(70, "forms:update")
    assert client.get(URL, headers=manager).status_code == 403
    assert put(client, manager, etag="x").status_code == 403
    for method in ("get", "put"):
        res = client.request(method, URL, headers=OTHER_ADMIN, **({"json": {}} if method == "put" else {}))
        assert error_of(res) == (404, "forms.not_found")
    assert client.get(URL).status_code == 401
    assert client.put(URL, headers=ADMIN, json={}).status_code == 428
    assert put(client, etag="older").status_code == 409


def test_the_ready_made_dashboard_follows_them(client, form):
    def kinds(key):
        made = client.get("/dashboards/ready-made/7", headers=ADMIN).json()["definition"]["widgets"]
        return [w["chart"]["type"] for w in made for d in w["chart"]["query"]["dimensions"] if d["field"] == f"answers.{key}"]

    assert kinds("one7") == ["bar"] and kinds("many7") == ["bar"]
    put(client, questions={"one7": ["pie", "answers", "table"], "many7": [], "scale7": ["average"]})
    assert kinds("one7") == ["pie", "table"] and kinds("many7") == [] and kinds("scale7") == []
    made = client.get("/dashboards/ready-made/7", headers=ADMIN).json()["definition"]
    for i, w in enumerate(made["widgets"]):  # every one of them can be saved
        _, fields, _, _ = service._source(None, SimpleNamespace(
            organisation_id=MINE, id=90, is_admin=True, permissions=[], assigned_unit_ids=[]), 7)
        service._ensure_shape(service.Chart.model_validate(w["chart"]), fields, str(i))


# --- links (T4.9.3) -----------------------------------------------------------------------------


@pytest.fixture
def linked(world, monkeypatch):
    world.links = {}

    def add(db, row):
        row.id, row.created_at = len(world.links) + 1, datetime.now(timezone.utc)
        world.links[row.id] = row
        return row

    monkeypatch.setattr(links.repository, "list_links", lambda db, d, org, now: [
        x for x in world.links.values() if (x.dashboard_id, x.organisation_id) == (d, org) and x.expires_at > now])
    monkeypatch.setattr(links.repository, "get_link", lambda db, i, org: next(
        (x for x in world.links.values() if (x.id, x.organisation_id) == (i, org)), None))
    world.add_link = add
    world.makers = {}
    monkeypatch.setattr(auth, "principal_of", lambda db, i, org: world.makers.get(i, auth.EmployeePrincipal(
        id=i, jti="job", organisation_id=MINE, permissions=ALL, is_admin=True)) if org == MINE else None)
    monkeypatch.setattr(repository, "list_shares", lambda db, dashboard_id, organisation_id: [])
    return world


def make_link(client, world, monkeypatch, dashboard_id, token=ADMIN, **body):
    with monkeypatch.context() as patch:
        patch.setattr(links.repository, "add", world.add_link)
        return client.post(f"/dashboards/{dashboard_id}/links", headers=token, json=body)


def test_a_link_opens_a_private_dashboard_only_to_look_at(client, linked, monkeypatch):
    made = create(client, widget("w1", 7), visibility="private")
    url = f"/dashboards/{made['id']}"
    viewer = who(70, *ALL, "submissions:read", unit_id=31, assigned_unit_ids=[31])
    assert client.get(url, headers=viewer).status_code == 404
    link = make_link(client, linked, monkeypatch, made["id"], days=3).json()
    opened = client.get(f"/dashboards/shared/{link['token']}", headers=viewer)
    assert opened.status_code == 200, opened.text
    assert not any(opened.json()[k] for k in ("can_edit", "can_delete", "can_share", "can_export"))
    # a source they can't see stays a locked place, and the dashboard itself stays private
    blind = client.get(f"/dashboards/shared/{link['token']}", headers=who(71, "dashboards:read")).json()
    assert blind["definition"]["widgets"] == [{"id": "w1", "x": 0, "y": 0, "w": 6, "h": 4, "locked": True}]
    assert client.get(url, headers=viewer).status_code == 404


def test_a_link_that_does_not_work_says_nothing(client, linked, monkeypatch):
    made = create(client, widget("w1", 7))
    link = make_link(client, linked, monkeypatch, made["id"]).json()
    row = linked.links[link["id"]]

    def opens(token, as_=ADMIN):
        res = client.get(f"/dashboards/shared/{token}", headers=as_)
        return error_of(res)

    gone = (404, "dashboards.link_not_found")
    payload = {"l": row.id, "o": MINE}
    assert opens(link["token"]) == (200, None)
    assert opens(link["token"], OTHER_ADMIN) == gone
    assert opens(link["token"][:-2] + "xx") == gone and opens("x") == gone
    assert opens(signing.sign(payload, purpose="prefill", secret=FormsEnv.FORM_LINK_SECRET)) == gone
    assert opens(signing.sign(payload, purpose=links.PURPOSE, secret="guess")) == gone
    assert client.get(f"/dashboards/shared/{link['token']}", headers=who(72, "submissions:read")).status_code == 403
    assert client.get(f"/dashboards/shared/{link['token']}").status_code == 401
    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert opens(link["token"]) == gone
    del linked.links[row.id]
    assert opens(link["token"]) == gone


def test_a_link_works_only_while_its_maker_may_share(client, linked, monkeypatch):
    made = create(client, widget("w1", 7))
    link = make_link(client, linked, monkeypatch, made["id"]).json()
    maker = linked.links[link["id"]].created_by
    url, listed = f"/dashboards/shared/{link['token']}", f"/dashboards/{made['id']}/links"
    assert client.get(url, headers=ADMIN).status_code == 200 and link["works"] is True
    another = auth.EmployeePrincipal(id=maker, jti="job", organisation_id=MINE, permissions=["dashboards:read"])
    for now in (None, another):
        linked.makers[maker] = now
        assert error_of(client.get(url, headers=ADMIN)) == (404, "dashboards.link_not_found")
        assert client.get(listed, headers=ADMIN).json()["items"][0]["works"] is False


@pytest.mark.parametrize("before, shared, after, ends", [
    ("data", [], "private", True), ("private", [31], "private", True),
    ("private", [], "data", False), ("data", [], "data", False),
])
def test_made_private_again_its_links_end(client, linked, monkeypatch, before, shared, after, ends):
    made = create(client, widget("w1", 7), visibility=before)
    asked = []
    rows = [DashboardShare(organisation_id=MINE, dashboard_id=made["id"], unit_id=i, can_edit=False) for i in shared]
    monkeypatch.setattr(repository, "list_shares", lambda db, d, org: rows)
    monkeypatch.setattr(repository, "replace_shares", lambda *a: None)
    monkeypatch.setattr(sharing, "names", lambda db, kind, ids, employee: {i: "x" for i in ids})
    monkeypatch.setattr(repository, "end_links", lambda db, d, org: asked.append((d, org)) or 1)
    url = f"/dashboards/{made['id']}/sharing"
    etag = client.get(url, headers=ADMIN).json()["etag"]
    res = client.put(url, headers={**ADMIN, "If-Match": etag}, json={"visibility": after, "shares": []})
    assert res.status_code == 200, res.text
    assert asked == ([(made["id"], MINE)] if ends else [])


def test_a_schedule_says_that_somebody_gets_nothing(client, linked, monkeypatch):
    made = create(client, widget("w1", 7), visibility="private")
    row = DashboardSchedule(
        id=3, organisation_id=MINE, dashboard_id=made["id"], created_by=1, frequency="daily", hour=8, period="all",
        recipient_ids=[91, 92], is_active=True, next_run_at=datetime(2027, 1, 1, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(repository, "list_schedules", lambda db, d, org: [row])
    monkeypatch.setattr(schedules, "_zone", lambda db, org: "UTC")
    monkeypatch.setattr(schedules, "_names", lambda db, ids, employee: {})

    def said():
        return client.get(f"/dashboards/{made['id']}/schedules", headers=ADMIN).json()["items"][0]["some_skipped"]

    assert said() is False
    linked.makers[92] = None
    assert said() is True
    linked.makers[92] = auth.EmployeePrincipal(id=92, jti="job", organisation_id=MINE, permissions=["dashboards:read"])
    assert said() is True  # it is private, and not shared with them


def test_only_its_maker_and_admins_hand_out_links(client, linked, monkeypatch):
    made = create(client, widget("w1", 7), visibility="data")
    for path in ("links", "schedules"):
        assert client.get(f"/dashboards/{made['id']}/{path}", headers=REVIEWER).status_code == 403
        assert client.get(f"/dashboards/{made['id']}/{path}", headers=OTHER_ADMIN).status_code == 404
    assert make_link(client, linked, monkeypatch, made["id"], REVIEWER).status_code == 403
    for days in (0, 91):
        assert make_link(client, linked, monkeypatch, made["id"], days=days).status_code == 422


# --- files (T4.9.2) --------------------------------------------------------------------------------


def test_files_are_off_without_a_browser(client, world):
    made = create(client, widget("w1", 7))
    assert made["can_export"] is False
    res = client.post(f"/dashboards/{made['id']}/files", headers=ADMIN, json={"format": "pdf"})
    assert error_of(res) == (503, "dashboards.files_off")


class Asked:
    """A request of the page, as Playwright hands it to the handler."""

    def __init__(self, url, method="GET", body=None):
        self.request = SimpleNamespace(url=url, method=method, post_data_buffer=body, headers={"cookie": "x=1", "accept-language": "ar", "content-type": "application/json"})
        self.became = None

    def fulfill(self, **answer): self.became = answer
    def abort(self): self.became = "aborted"
    def continue_(self): self.became = "sent on"


def test_the_page_is_answered_as_the_person_and_reaches_nothing_else(client, world, db, monkeypatch):
    from contextlib import nullcontext

    made = create(client, widget("w1", 7), visibility="data")
    monkeypatch.setattr(renderer, "organisation_session", lambda organisation_id: nullcontext(db))
    person = auth.EmployeePrincipal(
        id=91, jti="job", organisation_id=MINE, permissions=["dashboards:read", "submissions:read"], unit_id=31,
        assigned_unit_ids=[32],
    )
    handle = renderer.answerer(person, made["id"], "http://app.test:3000")

    def ask(*args):
        asked = Asked(*args)
        handle(asked)
        return asked.became

    api = "http://api.test:8000/dashboards"
    assert ask(f"{api}/{made['id']}")["status"] == 200
    assert ask(f"{api}/query", "POST", json.dumps({"query": q()}).encode())["status"] == 200
    assert "unit_id" in str(world.statements[-1])  # their units, not everybody's
    assert ask("http://app.test:3000/_next/static/a.js") == "sent on"
    for url, method in (
        (f"{api}/{made['id'] + 1}", "GET"), (api, "GET"), (api, "POST"), (f"{api}/{made['id']}", "DELETE"),
        (f"{api}/{made['id']}/sharing", "GET"), (f"{api}/records", "POST"), ("http://api.test:8000/employees", "GET"),
        ("http://169.254.169.254/latest/meta-data", "GET"), ("http://app.test:3000/x", "POST"),
        ("http://app.test:3001/", "GET"), ("file:///etc/passwd", "GET"),
    ):
        assert ask(url, method) == "aborted", (method, url)


# --- schedules and snapshots (T4.9.4) ---------------------------------------------------------------


@pytest.mark.parametrize("frequency, day, hour, after, expected", [
    ("daily", None, 8, "2027-01-02T05:59:00", "2027-01-02T06:00:00"),
    ("daily", None, 8, "2027-01-02T06:00:00", "2027-01-03T06:00:00"),
    ("weekly", 0, 8, "2027-01-02T12:00:00", "2027-01-04T06:00:00"),
    ("monthly", 28, 0, "2027-01-28T00:00:00", "2027-02-27T22:00:00"),
    # the clock goes forward on 30 April 2027: eight is an hour earlier after it
    ("daily", None, 8, "2027-04-30T12:00:00", "2027-05-01T05:00:00"),
])
def test_when_a_schedule_runs_next(frequency, day, hour, after, expected):
    at = schedules.next_run(frequency, day, hour, "Africa/Cairo", after=datetime.fromisoformat(after + "+00:00"))
    assert at == datetime.fromisoformat(expected + "+00:00")


def test_which_days_a_snapshot_covers():
    on = date(2027, 3, 1)
    assert schedules.days_of("all", on) == (None, None)
    assert schedules.days_of("day", on) == (date(2027, 2, 28), date(2027, 2, 28))
    assert schedules.days_of("week", on) == (date(2027, 2, 22), date(2027, 2, 28))
    assert schedules.days_of("month", on) == (date(2027, 2, 1), date(2027, 2, 28))


@pytest.mark.parametrize("bad", [
    {"frequency": "weekly"}, {"frequency": "weekly", "day": 7}, {"frequency": "monthly", "day": 29},
    {"frequency": "daily", "day": 1}, {"hour": 24}, {"recipient_ids": []}, {"recipient_ids": list(range(1, 60))},
    {"organisation_id": 1},
])
def test_a_schedule_that_cannot_be(client, world, bad):
    made = create(client, widget("w1", 7))
    body = {"frequency": "daily", "hour": 8, "recipient_ids": [91], **bad}
    assert client.post(f"/dashboards/{made['id']}/schedules", headers=ADMIN, json=body).status_code == 422


@pytest.fixture
def taken(client, world, monkeypatch, db):
    """A snapshot of a chart on form 7, taken for employee 91."""
    made = create(client, widget("w1", 7), visibility="data")
    world.anonymous = []
    monkeypatch.setattr(repository, "anonymous_forms", lambda db, organisation_id: world.anonymous)
    monkeypatch.setattr(DashboardsEnv, "DASHBOARD_CACHE_SECONDS", 0)
    world.people = {91: auth.EmployeePrincipal(
        id=91, jti="job", organisation_id=MINE, permissions=["dashboards:read", "submissions:read"], unit_id=31,
        assigned_unit_ids=[32])}
    monkeypatch.setattr(auth, "principal_of", lambda db, i, org: world.people.get(i) if org == MINE else None)
    row = DashboardSnapshot(
        id=5, organisation_id=MINE, dashboard_id=made["id"], recipient_id=91, status="pending", attempts=0,
        next_attempt_at=datetime(2026, 1, 1, tzinfo=timezone.utc), period_from=date(2026, 12, 1), period_to=date(2026, 12, 7),
    )
    monkeypatch.setattr(repository, "get_snapshot", lambda db, i, org, **_: row if (i, org) == (5, MINE) else None)
    monkeypatch.setattr(db, "refresh", lambda obj, **_: None, raising=False)
    world.told = []
    monkeypatch.setattr(snapshots.notifications, "notify", lambda db, **said: world.told.append(said))
    world.rows, world.snapshot = [{"d0": "late", "m0": 4}], row
    return world


OPENS = who(91, "dashboards:read", "submissions:read", unit_id=31, assigned_unit_ids=[32])


def test_a_snapshot_is_taken_as_its_person_and_opens_for_them_alone(client, taken, db):
    assert snapshots.take(db, MINE, 5) == "sent"
    assert taken.told[0]["recipient_ids"] == [91] and taken.told[0]["link"] == "/visualisation/snapshots/5"
    assert "unit_id" in str(taken.statements[-1]) and "4" not in str(taken.told[0]["params"])
    taken.rows = [{"d0": "late", "m0": 99}]  # later
    read = client.get("/dashboards/snapshots/5", headers=OPENS).json()
    assert read["results"]["w1"]["rows"] == [{"status": "late", "n": 4}] and read["results"]["w1"]["scope"] == "units"
    for other in (ADMIN, OTHER_ADMIN, who(92, *ALL, "submissions:read")):
        res = client.get("/dashboards/snapshots/5", headers=other)
        assert error_of(res) == (404, "dashboards.snapshot_not_found")
    assert snapshots.take(db, MINE, 5) == "nothing"  # once
    taken.snapshot.taken_at -= timedelta(days=DashboardsEnv.DASHBOARD_SNAPSHOT_DAYS + 1)
    assert client.get("/dashboards/snapshots/5", headers=OPENS).status_code == 404


@pytest.mark.parametrize("now", ["fewer units", "other units", "anonymous"])
def test_what_they_may_not_see_any_more_is_locked(client, taken, db, now):
    snapshots.take(db, MINE, 5)
    token = OPENS
    if now == "anonymous":
        taken.anonymous = [7]
    else:
        token = who(91, "dashboards:read", "submissions:read", unit_id=31 if now == "fewer units" else 40, assigned_unit_ids=[])
    read = client.get("/dashboards/snapshots/5", headers=token).json()
    assert read["definition"]["widgets"][0]["locked"] is True and read["results"] == {}


def test_one_taken_while_responses_are_erased_is_taken_again(taken, db, monkeypatch):
    def erased_meanwhile(obj, **_):
        obj.next_attempt_at = datetime(2026, 1, 2, tzinfo=timezone.utc)  # as forget leaves it
    monkeypatch.setattr(db, "refresh", erased_meanwhile, raising=False)
    assert snapshots.take(db, MINE, 5) == "nothing"
    assert taken.snapshot.status == "pending" and taken.snapshot.answers is None and taken.told == []


def test_the_state_follows_what_is_kept_from_somebody_about_themselves(taken):
    person = taken.people[91]
    rule = snapshots._rule_about_them
    assert rule(person) == rule(person.model_copy())
    for change in ({"permissions": ["dashboards:read"]}, {"is_admin": True}):
        assert rule(person) != rule(person.model_copy(update=change))


def test_another_form_made_anonymous_locks_nothing(client, taken, db):
    snapshots.take(db, MINE, 5)
    taken.anonymous = [9]
    assert client.get("/dashboards/snapshots/5", headers=OPENS).json()["results"]["w1"]["rows"]


def test_who_lost_the_dashboard_lost_the_snapshot(client, taken, db):
    snapshots.take(db, MINE, 5)
    assert client.get("/dashboards/snapshots/5", headers=who(91, "dashboards:read")).status_code == 404


@pytest.mark.parametrize("why", ["left", "no permission", "no data"])
def test_who_may_not_open_it_is_sent_nothing(taken, db, why):
    person = taken.people.pop(91)
    if why != "left":
        kept = ["submissions:read"] if why == "no permission" else ["dashboards:read"]
        taken.people[91] = person.model_copy(update={"permissions": kept})
    assert snapshots.take(db, MINE, 5) == "skipped"
    assert taken.told == [] and taken.snapshot.definition is None and not taken.statements


def test_a_schedule_whose_maker_may_not_share_any_more_stops(taken, db, monkeypatch):
    row = DashboardSchedule(
        id=3, organisation_id=MINE, dashboard_id=taken.snapshot.dashboard_id, created_by=91, frequency="daily", hour=8,
        period="week", recipient_ids=[91, 92], is_active=True, next_run_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(repository, "get_schedule", lambda db, i, org, **_: row)
    monkeypatch.setattr(auth, "organisation_ended", lambda db, org: False)
    assert snapshots.start(db, MINE, 3) is False and row.is_active is False
    taken.people[90] = taken.people[91].model_copy(update={"id": 90, "is_admin": True, "permissions": ALL})
    row.created_by, row.is_active, row.next_run_at = 90, True, datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert snapshots.start(db, MINE, 3) is True
    # 92 isn't there any more; those missed are one
    assert [s.recipient_id for s in db.added if isinstance(s, DashboardSnapshot)] == [91]
    assert row.next_run_at > datetime.now(timezone.utc) and snapshots.start(db, MINE, 3) is False


# --- the migration, and an ended subscription ---------------------------------------------------------


def test_the_migration_protects_its_tables():
    up, down = (render(*args) for args in (("upgrade", "5a6b7c8d9e0f", "6b7c8d9e0f1a"), ("downgrade", "6b7c8d9e0f1a", "5a6b7c8d9e0f")))
    for table in ("dashboard_links", "dashboard_files", "dashboard_schedules", "dashboard_snapshots"):
        assert f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY" in up and f"DROP TABLE {table}" in down


def test_an_ended_subscription_hands_out_nothing():
    for path in ("/dashboards/1/links", "/dashboards/1/files", "/dashboards/1/schedules"):
        assert not policy.is_read_only_request("POST", path)
