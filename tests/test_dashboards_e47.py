"""E4.7: calculated measures, the new kinds of charts, what is behind a mark,
who a dashboard is shared with, and the answers kept in Redis."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
import redis
from pydantic import ValidationError

from common.errors import AppError
from common.events.registry import handlers_for
from modules.audit.model import AuditEvent
from modules.dashboards import cache, compiler, handlers, others, records, repository, rows, service
from modules.dashboards.calculated import expand, put_together
from modules.dashboards.model import CalculatedMeasure, Dashboard, DashboardShare
from modules.employees import repository as employees_repository
from modules.forms.model import FormField
from modules.roles import repository as roles_repository
from modules.schemas.dto import CalculatedMeasure as Definition, Query
from modules.subscriptions import policy
from modules.submissions import service as submissions_service
from modules.units import repository as units_repository
from modules.units.dto import UnitCreate, UnitRead, UnitUpdate
from modules.workflows import repository as workflows_repository
from tests.conftest import republish
from tests.test_dashboards_e38 import (  # noqa: F401  (world is a fixture)
    ADMIN, ALL, AUTHOR, MINE, NOBODY, OTHER, OTHER_ADMIN, PG, REVIEWER, ask, by, chart, create, error_of, held, q, who,
    widget, world,
)
from tests.test_rls import render

FORM7 = {"type": "form", "form_id": 7}
EDITOR = who(93, *ALL, role_id=4, unit_id=33)


def share_of(happy=9, **more):
    """The share of the answers that are `happy` or more."""
    return {
        "source": FORM7,
        "inputs": [{"name": "good", "agg": "count", "filters": {">=": [{"var": "answers.scale7"}, happy]}},
                   {"name": "all", "agg": "count", "field": "answers.scale7"}],
        "formula": {"*": [{"/": [{"var": "good"}, {"var": "all"}]}, 100]}, **more,
    }


def measured(measure_id=1, name="share"):
    return {"name": name, "agg": "calculated", "measure_id": measure_id}


@pytest.fixture
def more(world, monkeypatch):
    """`world` with shares and calculated measures, kept in memory by the
    repository's own scoping."""
    world.shares, world.measures = [], {}

    def shared_with(db, ids, organisation_id, *, employee_id, role_id, unit_id):
        above = {33: {33, 31}}.get(unit_id, {unit_id})
        found = {}
        for s in world.shares:
            theirs = s.employee_id == employee_id or (s.role_id is not None and s.role_id == role_id) or s.unit_id in above - {None}
            if s.organisation_id == organisation_id and s.dashboard_id in ids and theirs:
                found[s.dashboard_id] = found.get(s.dashboard_id, False) or s.can_edit
        return found

    def replace(db, dashboard_id, organisation_id, shares):
        world.shares[:] = [s for s in world.shares if s.dashboard_id != dashboard_id] + list(shares)

    def of(organisation_id, form_id=None, source_key=None):
        return [m for m in world.measures.values()
                if m.organisation_id == organisation_id and (m.form_id, m.source_key) == (form_id, source_key)]

    added = repository.add

    def add(db, row):
        if not isinstance(row, CalculatedMeasure):
            return added(db, row)
        row.id = len(world.measures) + 1
        world.measures[row.id] = row
        return row

    monkeypatch.setattr(repository, "shared_with", shared_with)
    monkeypatch.setattr(repository, "list_shares", lambda db, id_, org: [s for s in world.shares if s.dashboard_id == id_])
    monkeypatch.setattr(repository, "replace_shares", replace)
    monkeypatch.setattr(repository, "end_links", lambda db, dashboard_id, org: 0)
    monkeypatch.setattr(repository, "dashboards_on_form", lambda db, org, form_id: [
        d for d in world.dashboards.values() if d.organisation_id == org and form_id in d.form_ids])
    monkeypatch.setattr(repository, "list_measures", lambda db, org, **w: of(org, **w))
    monkeypatch.setattr(repository, "count_measures", lambda db, org, **w: len(of(org, **w)))
    monkeypatch.setattr(repository, "measures_by_id", lambda db, org, ids, **w: {m.id: m for m in of(org, **w) if m.id in ids})
    monkeypatch.setattr(repository, "get_measure", lambda db, id_, org, lock=False: next(
        (m for m in world.measures.values() if m.id == id_ and m.organisation_id == org), None))
    monkeypatch.setattr(repository, "count_measure_users", lambda db, org, id_: world.users)
    monkeypatch.setattr(repository, "add", add)
    world.users = 0
    monkeypatch.setattr(roles_repository, "names_in_organisation", lambda db, ids, org: {i: f"Role {i}" for i in ids if i in (4, 5) and org == MINE})
    monkeypatch.setattr(units_repository, "names_in_organisation", lambda db, ids, org, **_: {i: f"Unit {i}" for i in ids if i in (31, 32, 33) and org == MINE})

    def people(db, ids, org, *, unit_ids=None):
        return {i: f"Person {i}" for i in ids if org == MINE and i in (1, 91, 92, 93) and (unit_ids is None or i == 91)}
    monkeypatch.setattr(employees_repository, "names_in_organisation", people)
    return world


def make_measure(client, token=ADMIN, name="Happy share", **definition):
    res = client.post("/dashboards/measures", headers=token, json={"name": name, "definition": share_of(**definition)})
    assert res.status_code == 201, res.text
    return res.json()


# --- calculated measures (T4.7.1) ----------------------------------------------------


@pytest.mark.parametrize("bad", [
    {"formula": {"/": [{"var": "good"}, {"var": "nothing"}]}},
    {"formula": {"var": ""}},
    {"formula": {"var": {"var": "good"}}},
    {"formula": {"lower": ["x"]}},
    {"formula": {"+": [1] * 70}},
    {"inputs": []},
    {"inputs": [{"name": "a", "agg": "avg"}]},
    {"inputs": [{"name": "a", "agg": "count"}] * 2, "formula": 1},
    {"inputs": [{"name": "a", "agg": "calculated", "measure_id": 1}], "formula": 1},
    # not a number, whatever it reads: its charts would always be empty
    {"formula": "x"}, {"formula": [1, 2]}, {"formula": True}, {"formula": None}, {"formula": {">": [{"var": "good"}, 1]}},
    {"formula": {"not": [{"var": "good"}]}}, {"formula": {"if": [{">": [{"var": "good"}, 1]}, "many", "few"]}},
    {"formula": {"*": [{"var": "good"}, "x"]}}, {"formula": {"+": [{"var": "good"}, [1]]}},
    {"formula": {"if": [{"var": "good"}, None, None]}},
])
def test_a_formula_reads_only_its_own_numbers(bad):
    Definition.model_validate(share_of())
    with pytest.raises(ValidationError):
        Definition.model_validate(share_of(**bad))


def test_a_measure_names_one_only_when_it_is_calculated():
    for bad in ({"agg": "calculated"}, {"agg": "count", "measure_id": 1}, {"agg": "calculated", "measure_id": 1, "field": "score"}):
        with pytest.raises(ValidationError):
            Query.model_validate(q(measures=[{"name": "m", **bad}]))
    # a chart from before is stored as it was
    assert "measure_id" not in json.dumps(Query.model_validate(q()).to_json())


def test_one_measure_serves_any_chart_of_its_source(client, more):
    made = make_measure(client)
    more.rows = [{"d0": "submitted", "m0": 3, "m1": 1, "m2": 4}, {"d0": "late", "m0": 2, "m1": 0, "m2": 0}]
    res = ask(client, ADMIN, q(dimensions=by("status"), measures=[{"name": "n", "agg": "count"}, measured(made["id"])]))
    assert res.status_code == 200, res.text
    # nothing of nothing isn't a number
    assert res.json()["rows"] == [{"status": "submitted", "n": 3, "share": 25}, {"status": "late", "n": 2, "share": None}]
    assert [c["label"] for c in res.json()["columns"]][-1] == "Happy share"
    sql = str(more.statements[-1])
    assert "m1" in sql and "m2" in sql and 9.0 in held(more.statements[-1])
    create(client, widget("a", 7, type="kpi", measures=[measured(made["id"])]), widget("b", 7, measures=[measured(made["id"])], dimensions=by("unit"), y=4))
    assert client.get("/dashboards/sources/forms/7", headers=ADMIN).json()["measures"] == [made]


def test_a_measure_of_another_source_or_organisation_is_not_there(client, more):
    made = make_measure(client)
    for query in (q(9, measures=[measured(made["id"])]), q(7, measures=[measured(99)])):
        assert error_of(ask(client, ADMIN, query)) == (422, "dashboards.measure_unavailable")
    assert error_of(ask(client, OTHER_ADMIN, q(8, measures=[measured(made["id"])]))) == (422, "dashboards.measure_unavailable")
    for method, body in (("patch", {"json": {"name": "x"}}), ("delete", {})):
        res = getattr(client, method)(f"/dashboards/measures/{made['id']}", headers=OTHER_ADMIN, **body)
        assert error_of(res) == (404, "dashboards.measure_not_found")


def test_a_measure_is_made_only_on_a_source_the_caller_sees(client, more):
    def make(token, definition):
        return client.post("/dashboards/measures", headers=token, json={"name": "M", "definition": definition})

    assert make(AUTHOR, share_of()).status_code == 201
    for token, form_id in ((NOBODY, 7), (ADMIN, 8), (ADMIN, 999), (OTHER_ADMIN, 7)):
        assert error_of(make(token, {**share_of(), "source": {"type": "form", "form_id": form_id}})) == (422, "dashboards.measure_source")
    # by the same list of fields as a chart: a written answer isn't on it
    hidden = share_of(inputs=[{"name": "a", "agg": "count", "field": "answers.said7"}], formula={"var": "a"})
    assert error_of(make(ADMIN, hidden)) == (422, "dashboards.unknown_field")
    hidden = share_of(inputs=[{"name": "a", "agg": "count", "filters": {"==": [{"var": "answers.mail7"}, "a@b.c"]}}], formula={"var": "a"})
    assert error_of(make(ADMIN, hidden)) == (422, "dashboards.unknown_field")
    assert make(who(5, "dashboards:read", is_admin=True), share_of()).status_code == 403


def test_only_its_maker_and_admins_change_a_measure(client, db, more):
    made = make_measure(client, AUTHOR)
    url = f"/dashboards/measures/{made['id']}"
    assert error_of(client.patch(url, headers=REVIEWER, json={"name": "x"})) == (403, "dashboards.measure_denied")
    assert error_of(client.delete(url, headers=REVIEWER)) == (403, "dashboards.measure_denied")
    assert error_of(client.patch(url, headers=AUTHOR, json={"name": "x"})) == (428, "dashboards.measure_if_match")
    assert error_of(client.patch(url, headers={**AUTHOR, "If-Match": "old"}, json={"name": "x"})) == (409, "dashboards.measure_changed")
    res = client.patch(url, headers={**ADMIN, "If-Match": made["etag"]}, json={"definition": share_of(8)})
    assert res.status_code == 200 and res.json()["etag"] != made["etag"]
    moved = {**share_of(), "source": {"type": "form", "form_id": 9}}
    res = client.patch(url, headers={**ADMIN, "If-Match": res.json()["etag"]}, json={"definition": moved})
    assert error_of(res) == (422, "dashboards.measure_source")
    more.users = 2
    assert error_of(client.delete(url, headers=AUTHOR)) == (409, "dashboards.measure_in_use")
    # what it asks is never logged
    logged = [e for e in db.added if isinstance(e, AuditEvent)]
    assert logged and "scale7" not in str([e.data for e in logged])


def plan_of(query, **definition):
    return expand(Query.model_validate(query), {1: Definition.model_validate(share_of(**definition))})


def test_sorting_by_a_formula_sees_every_group_first():
    plan = plan_of(q(dimensions=by("unit"), measures=[measured()], sort=[{"by": "share", "direction": "desc"}], limit=2))
    assert plan.limit == 10_000 and plan.sort == []
    found = [{"d0": i, "m0": good, "m1": n} for i, (good, n) in enumerate([(1, 4), (0, 0), (3, 4), (1, 1)])]
    assert put_together(plan, found) == ([{"d0": 3, "m0": 100}, {"d0": 2, "m0": 75}], True)
    up = plan_of(q(dimensions=by("unit"), measures=[measured()], sort=[{"by": "share"}]))
    # nothing comes last either way
    assert [r["m0"] for r in put_together(up, found)[0]] == [25, 75, 100, None]
    for sort in ([{"by": "unit"}, {"by": "share"}], [{"by": "share"}, {"by": "other"}]):
        with pytest.raises(AppError) as said:
            plan_of(q(dimensions=by("unit"), measures=[measured(), measured(name="other")], sort=sort))
        assert said.value.code == "dashboards.sort_calculated"


@pytest.mark.parametrize("formula, value", [
    ({"round": [{"*": [{"var": "good"}, 1e300]}, 10]}, None),  # past what a number holds
    ({"/": [{"var": "good"}, 0]}, None), ({"if": [{">": [{"var": "all"}, 3]}, 1, 0]}, 1),
])
def test_a_formula_gives_a_number_or_nothing(formula, value):
    plan = plan_of(q(measures=[measured()]), formula=formula)
    assert put_together(plan, [{"m0": 1e10, "m1": 4}])[0] == [{"m0": value}]


def test_how_many_numbers_one_chart_may_ask_for():
    with pytest.raises(AppError) as said:
        plan_of(q(measures=[measured(name=f"m{i}") for i in range(20)] ), inputs=[
            {"name": f"i{i}", "agg": "count"} for i in range(3)], formula={"var": "i0"})
    assert said.value.code == "dashboards.too_many_measures"


# --- the shapes of the new charts (T4.7.2, T4.7.3) ------------------------------------


def saved(client, **parts):
    type_ = parts.pop("type")
    return client.post("/dashboards/queries", headers=ADMIN, json={"name": "S", "definition": chart(7, type_, **parts)})


@pytest.fixture
def scored(more):
    form = more.forms[7]
    form.fields.append(FormField(id=799, key="nps7", question="Recommend?", type="nps", options=None, order=20,
                                 is_required=False, score_weight=0, config=None))
    republish(form)
    return more


TWO = [{"name": "a", "agg": "count"}, {"name": "b", "agg": "avg", "field": "score"}]


@pytest.mark.parametrize("good", [
    {"type": "stacked_bar", "dimensions": by("status", "answers.one7")},
    {"type": "heatmap", "dimensions": by("status", "answers.many7"), "measures": [TWO[1]]},
    {"type": "nps", "dimensions": by("answers.nps7")},
    {"type": "funnel", "dimensions": by("answers.one7")},
    {"type": "funnel", "measures": TWO},
    {"type": "scatter", "dimensions": by("employee"), "measures": TWO},
    {"type": "map", "dimensions": by("branch")},
    {"type": "map", "dimensions": by("unit"), "measures": [TWO[1]]},
])
def test_what_each_new_chart_can_draw(client, scored, good):
    assert saved(client, **good).status_code == 201, saved(client, **good).text


@pytest.mark.parametrize("bad", [
    {"type": "stacked_bar", "dimensions": by("status")},
    {"type": "stacked_bar", "dimensions": by("status", "unit"), "measures": [TWO[1]]},  # averages don't add up
    {"type": "stacked_bar", "dimensions": by("status", "answers.many7")},
    {"type": "nps", "dimensions": by("answers.scale7")},
    {"type": "nps", "dimensions": by("answers.nps7"), "limit": 5},  # a point would be cut off
    {"type": "nps", "dimensions": by("answers.nps7"), "measures": [TWO[1]]},
    {"type": "heatmap", "dimensions": by("status")},
    {"type": "funnel", "dimensions": by("answers.many7")},
    {"type": "funnel", "measures": TWO[:1]},
    {"type": "scatter", "dimensions": by("employee")},
    {"type": "map", "dimensions": by("employee")},
    {"type": "map", "dimensions": by("status")},
])
def test_what_they_can_t(client, scored, bad):
    assert error_of(saved(client, **bad)) == (422, "dashboards.chart_shape")


def test_places_come_only_when_asked_and_of_the_units_in_the_rows(client, more, monkeypatch):
    seen = []

    def places(db, ids, organisation_id):
        seen.append((list(ids), organisation_id))
        return {31: (30.04, 31.24)}
    monkeypatch.setattr(units_repository, "places_in_organisation", places)
    more.rows = [{"d0": 31, "m0": 2}, {"d0": None, "m0": 1}]
    assert ask(client, ADMIN, q(dimensions=by("unit"))).json()["places"] == {} and seen == []
    res = client.post("/dashboards/query", headers=ADMIN, json={"query": q(dimensions=by("unit")), "places": True})
    assert res.json()["places"] == {"31": {"latitude": 30.04, "longitude": 31.24}} and seen == [([31], MINE)]


@pytest.mark.parametrize("place, fits", [
    ({"latitude": 30, "longitude": 31}, True), ({}, True), ({"latitude": None, "longitude": None}, True),
    ({"latitude": 30}, False), ({"latitude": 91, "longitude": 0}, False), ({"latitude": 0, "longitude": -181}, False),
    ({"latitude": None}, False), ({"latitude": float("nan"), "longitude": 1}, False),
])
def test_a_unit_s_place_is_whole(place, fits):
    for model, rest in ((UnitCreate, {"name": "A", "organisation_id": 1}), (UnitUpdate, {})):
        if fits:
            assert model(**rest, **place).latitude == place.get("latitude")
        else:
            with pytest.raises(ValidationError):
                model(**rest, **place)
    assert {"latitude", "longitude"} <= set(UnitRead.model_fields)


# --- what is behind a mark (T4.7.4) ----------------------------------------------------


@pytest.fixture
def behind(more, monkeypatch):
    """The rows a chart finds, and what the list of responses is asked for."""
    more.asked = []

    def listed(db, **how):
        more.asked.append(how)
        return [], 0
    monkeypatch.setattr(submissions_service, "list_submissions", listed)
    return more


def records_of(client, token, query=None, **more):
    return client.post("/dashboards/records", headers=token, json={"query": query or q(), **more})


def test_what_is_behind_a_mark_goes_through_the_list_s_own_rules(client, behind):
    behind.rows = [{"id": 12}, {"id": 11}]
    res = records_of(client, REVIEWER, q(dimensions=by("unit", "answers.one7")),
                     at=[{"field": "unit", "value": 32}, {"field": "answers.one7", "value": None}])
    assert res.status_code == 200 and res.json()["kind"] == "submission"
    sql, [how] = str(behind.statements[-1]), behind.asked
    assert "SELECT DISTINCT" in sql and "d1 IS NULL" in sql and "d0 =" in sql
    # the reviewer's own units still limit what is looked for
    assert [31, 32] in held(behind.statements[-1])
    assert (how["principal"].id, how["form_id"], how["only_ids"], how["mine_only"]) == (91, 7, [12, 11], False)


def test_records_are_refused_where_the_chart_is(client, behind):
    for token, form_id in ((NOBODY, 7), (OTHER_ADMIN, 7), (ADMIN, 8)):
        assert records_of(client, token, q(form_id)).status_code in (403, 404)
    assert behind.asked == [] and behind.statements == []
    for at, code in (([{"field": "status", "value": "late"}], "dashboards.unknown_field"),
                     ([{"field": "unit", "value": "1 OR 1=1"}], "dashboards.filter_unsupported"),
                     ([{"field": "unit", "value": 1}] * 2, "dashboards.unknown_field")):
        assert error_of(records_of(client, ADMIN, q(dimensions=by("unit")), at=at)) == (422, code)
    assert error_of(records_of(client, ADMIN, {**q(), "source": {"type": "table", "table_id": 4}})) == (422, "dashboards.no_records")
    assert client.post("/dashboards/records", json={"query": q()}).status_code == 401


def test_an_average_has_only_the_responses_with_a_value_behind_it(client, behind):
    records_of(client, ADMIN, q(measures=[TWO[1]]))
    assert "m0 IS NOT NULL" in str(behind.statements[-1])
    records_of(client, ADMIN, q(measures=TWO))  # all the rows are counted
    assert "IS NOT NULL) " not in str(behind.statements[-1]).rsplit("WHERE", 1)[1]


def test_the_runs_behind_a_chart_are_found_by_its_rule(monkeypatch):
    monkeypatch.setattr(workflows_repository, "get_workflow", lambda db, id_, org: SimpleNamespace(id=id_, name="Leave"))
    from tests.test_data_sources_e46 import person

    opened = others.open_source(None, person("workflows:read", units=(4,)), others.source_of("workflow_tasks", 2))
    asked = Query.model_validate({"source": {"type": "workflow_tasks", "workflow_id": 2}, "dimensions": by("step"),
                                  "measures": [{"name": "n", "agg": "count"}]})
    statement = rows.compile_rows(asked, opened.rows, at={"d0": "Manager"}).compile(dialect=PG)
    sql = str(statement)
    assert sql.startswith("SELECT DISTINCT") and "workflow_instances.id AS record" in sql
    # not one of an anonymous response, and only of their units
    assert "respondent_key" in sql and [4] in held(statement) and "Manager" in held(statement)


# --- sharing (T4.7.5) --------------------------------------------------------------------


def share(client, token=ADMIN, dashboard_id=1, visibility="private", shares=(), etag=None):
    if etag is None:
        etag = client.get(f"/dashboards/{dashboard_id}/sharing", headers=ADMIN).json().get("etag", "x")
    return client.put(f"/dashboards/{dashboard_id}/sharing", headers={**token, "If-Match": etag},
                      json={"visibility": visibility, "shares": list(shares)})


def opens(client, token, dashboard_id=1):
    return client.get(f"/dashboards/{dashboard_id}", headers=token).status_code == 200


def test_a_new_dashboard_is_its_maker_s_and_admins_only(client, more):
    res = client.post("/dashboards", headers=AUTHOR, json={"name": "Own", "definition": {"widgets": [widget("a", 7)]}})
    assert res.json()["visibility"] == "private"
    assert opens(client, AUTHOR) and opens(client, ADMIN)
    # who sees all of its data doesn't see the page, nor that it's there
    assert error_of(client.get("/dashboards/1", headers=REVIEWER)) == (404, "dashboards.not_found")
    assert service.broken_by_form(None, 7, SimpleNamespace(
        permissions=["dashboards:read", "submissions:read"], id=91, organisation_id=MINE, is_admin=False, role_id=None,
        unit_id=31, assigned_unit_ids=[31])) == []
    assert share(client, AUTHOR, visibility="data").status_code == 200
    assert opens(client, REVIEWER) and not opens(client, NOBODY)


@pytest.mark.parametrize("target", [{"kind": "employee", "id": 93}, {"kind": "role", "id": 4}, {"kind": "unit", "id": 31}])
def test_shared_with_a_person_a_role_or_a_unit_above_them(client, more, target):
    create(client, widget("a", 7, title="Secret title"), visibility="private",
           filters=[{"id": "f", "dimension": "unit", "label": "Secret label"}])
    assert not opens(client, EDITOR)
    assert share(client, shares=[target]).status_code == 200
    shown = client.get("/dashboards/1", headers=EDITOR)
    # the page, and nothing of a form they can't see: neither its data nor its names
    assert shown.json()["definition"]["widgets"] == [{"id": "a", "x": 0, "y": 0, "w": 6, "h": 4, "locked": True}]
    assert "Secret" not in shown.text and not shown.json()["can_edit"] and not shown.json()["can_share"]
    assert ask(client, EDITOR).status_code in (403, 404)
    assert not opens(client, NOBODY) and not opens(client, OTHER_ADMIN)
    assert share(client, shares=[]).status_code == 200 and not opens(client, EDITOR)


def test_a_share_needs_the_permission_all_the_same(client, more):
    create(client, widget("a", 7), visibility="private")
    share(client, shares=[{"kind": "employee", "id": 92, "can_edit": True}])
    assert client.get("/dashboards/1", headers=who(92, "submissions:read")).status_code == 403
    reader = who(92, "dashboards:read", "submissions:read", unit_id=31, assigned_unit_ids=[31])
    assert client.get("/dashboards/1", headers=reader).json()["can_edit"] is False


def test_looking_isn_t_editing_and_editing_isn_t_sharing(client, more):
    made = create(client, widget("a", 7), visibility="private")
    change = {"json": {"name": "New"}, "headers": {**REVIEWER, "If-Match": made["etag"]}}
    share(client, shares=[{"kind": "employee", "id": 91}])
    assert error_of(client.patch("/dashboards/1", **change)) == (403, "dashboards.hidden_widgets")
    share(client, shares=[{"kind": "employee", "id": 91, "can_edit": True}])
    assert client.patch("/dashboards/1", **change).status_code == 200
    for res in (client.get("/dashboards/1/sharing", headers=REVIEWER), share(client, REVIEWER, shares=[])):
        assert error_of(res) == (403, "dashboards.share_denied")
    assert client.delete("/dashboards/1", headers=REVIEWER).status_code == 403


def test_only_who_the_caller_may_read_is_added_or_named(client, db, more):
    create(client, widget("a", 7), token=AUTHOR, visibility="private")
    for target in ({"kind": "role", "id": 4}, {"kind": "employee", "id": 91}, {"kind": "unit", "id": 31}):
        assert error_of(share(client, AUTHOR, shares=[target])) == (422, "dashboards.share_unknown")
    reads = who(1, *ALL, "employees:read", unit_id=31, assigned_unit_ids=[31])
    assert share(client, reads, shares=[{"kind": "employee", "id": 91}]).status_code == 200
    # one of another unit, one that isn't there, and another organisation's: the same answer
    for id_ in (93, 999):
        assert error_of(share(client, reads, shares=[{"kind": "employee", "id": id_}])) == (422, "dashboards.share_unknown")
    share(client, shares=[{"kind": "employee", "id": 93}, {"kind": "role", "id": 4}])
    read = client.get("/dashboards/1/sharing", headers=AUTHOR).json()
    assert read["kinds"] == [] and [s["name"] for s in read["shares"]] == [None, None]
    # those there are may be kept by who can't read them
    assert share(client, AUTHOR, shares=[{"kind": "role", "id": 4}]).status_code == 200
    logged = [e for e in db.added if isinstance(e, AuditEvent) and e.action == "dashboard.shared"]
    assert logged[-1].data["role_ids"] == [4] and logged[-1].data["employee_ids"] == []


def test_sharing_is_changed_as_it_was_last_read(client, more):
    create(client, widget("a", 7), visibility="private")
    assert error_of(share(client, etag="old")) == (409, "dashboards.changed")
    res = client.put("/dashboards/1/sharing", headers=ADMIN, json={"visibility": "data", "shares": []})
    assert error_of(res) == (428, "dashboards.if_match_required")
    twice = [{"kind": "role", "id": 4}, {"kind": "role", "id": 4, "can_edit": True}]
    assert share(client, shares=twice).status_code == 422
    assert share(client, OTHER_ADMIN).status_code == 404


def test_the_list_asks_for_shares_of_one_organisation():
    ran = []
    fake = SimpleNamespace(scalar=lambda s: ran.append(s.compile(dialect=PG)) or 0, scalars=lambda s: [])
    repository.list_dashboards(fake, MINE, employee_id=5, everything=True, role_id=4, unit_id=33)
    sql = " ".join(str(ran[0]).split())
    assert "dashboards.visibility = " in sql and "units_above" in sql
    assert {v for k, v in ran[0].params.items() if "organisation" in k} == {MINE}
    repository.list_dashboards(fake, MINE, employee_id=5, everything=True)
    # no role or unit matches nothing, not every share without one
    assert "role_id" not in str(ran[1]) and "dashboard_shares.unit_id" not in str(ran[1])


# --- answers that are kept (T4.7.6) --------------------------------------------------------


class Redis:
    """Enough of one, in memory. `down`: it doesn't answer."""
    def __init__(self):
        self.kept, self.down, self.queue = {}, False, []

    def _up(self):
        if self.down:
            raise redis.ConnectionError("down")

    def mget(self, *keys):
        self._up()
        return [self.kept.get(k) for k in keys]

    def set(self, key, value, nx=False, ex=None):
        self._up()
        if not (nx and key in self.kept):
            self.kept[key] = value.encode() if isinstance(value, str) else value

    def get(self, key):
        return self.kept.get(key)

    def incrby(self, key, n):
        self.kept[key] = self.kept.get(key, 0) + n
        return self.kept[key]

    def expire(self, key, seconds):
        return True

    def pipeline(self):
        outer = self

        class Pipe:
            def __init__(self):
                self.calls = []

            def __getattr__(self, name):
                return lambda *a, **k: self.calls.append((name, a, k))

            def execute(self):
                outer._up()
                return [getattr(outer, name)(*a, **k) for name, a, k in self.calls]
        return Pipe()


@pytest.fixture
def kept(more, monkeypatch):
    store = Redis()
    more.redis, more.anonymous = store, []
    monkeypatch.setattr(cache, "get_redis", lambda: store)
    monkeypatch.setattr(cache, "_resting_until", 0.0)
    monkeypatch.setattr(repository, "anonymous_forms", lambda db, organisation_id: list(more.anonymous))
    more.rows = [{"m0": 5}]
    return more


def asked_of_the_database(world, *questions):
    before = len(world.statements)
    for question in questions:
        assert question().status_code == 200
    return len(world.statements) - before


def test_the_same_question_is_answered_once(client, kept):
    first, again = ask(client, ADMIN), ask(client, ADMIN)
    assert first.json() == again.json() and len(kept.statements) == 1


def test_nobody_gets_an_answer_with_other_limits(client, kept):
    other = who(94, *ALL, "submissions:read", unit_id=32, assigned_unit_ids=[32, 33])
    questions = [
        lambda: ask(client, ADMIN), lambda: ask(client, REVIEWER), lambda: ask(client, other),
        lambda: ask(client, OTHER_ADMIN, q(8)), lambda: ask(client, ADMIN, q(9)),
        lambda: ask(client, ADMIN, filters=[{"dimension": "status", "values": ["late"]}]),
        lambda: ask(client, ADMIN, filters=[{"dimension": "submitted_at", "from": "2026-01-01"}]),
        lambda: ask(client, ADMIN, q(filters={"==": [{"var": "answers.scale7"}, 1]})),
        lambda: ask(client, ADMIN, q(filters={"==": [{"var": "answers.scale7"}, 2]})),
    ]
    assert asked_of_the_database(kept, *questions) == len(questions)
    assert asked_of_the_database(kept, *questions) == 0
    # a permission is asked for every time, whatever is kept
    assert ask(client, NOBODY).status_code in (403, 404)
    # a form made anonymous shows other units at once
    kept.anonymous = [7]
    assert asked_of_the_database(kept, questions[0]) == 1


def test_an_event_clears_what_is_kept_of_its_organisation_only(client, kept):
    mine, theirs = (lambda: ask(client, ADMIN)), (lambda: ask(client, OTHER_ADMIN, q(8)))
    asked_of_the_database(kept, mine, theirs)
    for event_type in handlers.CLEARS:
        [clear] = [fn for name, fn in handlers_for(event_type).items() if "dashboards" in name]
        clear(None, SimpleNamespace(organisation_id=MINE))
        assert asked_of_the_database(kept, mine, theirs) == 1, event_type


def test_what_changed_while_it_was_worked_out_isn_t_kept_as_new(client, kept, monkeypatch):
    worked_out = repository.run_chart

    def slow(db, statement, **how):
        found = worked_out(db, statement, **how)
        cache.clear(MINE)  # a response came in meanwhile
        return found
    monkeypatch.setattr(repository, "run_chart", slow)
    ask(client, ADMIN)
    monkeypatch.setattr(repository, "run_chart", worked_out)
    assert asked_of_the_database(kept, lambda: ask(client, ADMIN)) == 1


def test_what_is_kept_has_no_names_and_a_limit(client, kept, monkeypatch):
    kept.rows = [{"d0": 31, "m0": 5}]
    ask(client, ADMIN, q(dimensions=by("unit")))
    text = " ".join(str(v) for v in kept.redis.kept.values())
    assert '"d0": 31' in text and "Unit 31" not in text
    monkeypatch.setattr(cache.DashboardsEnv, "DASHBOARD_CACHE_BYTES", 10)
    assert asked_of_the_database(kept, lambda: ask(client, ADMIN), lambda: ask(client, ADMIN)) == 2


def test_one_organisation_cannot_use_up_the_room_of_the_others(client, kept, monkeypatch):
    kept.rows = [{"m0": "x" * 200}]
    monkeypatch.setattr(cache.DashboardsEnv, "DASHBOARD_CACHE_BYTES", 2000)
    for i in range(30):
        ask(client, ADMIN, q(filters={"==": [{"var": "answers.scale7"}, i]}))
    theirs = lambda: ask(client, OTHER_ADMIN, q(8))  # noqa: E731
    assert asked_of_the_database(kept, theirs, theirs) == 1


def test_without_redis_every_chart_is_worked_out(client, kept):
    kept.redis.down = True
    assert asked_of_the_database(kept, lambda: ask(client, ADMIN), lambda: ask(client, ADMIN)) == 2
    cache.clear(MINE)  # and nothing fails


# --- a workflow's ready-made dashboard (T4.7.7) ---------------------------------------------


def test_a_workflow_s_ready_made_dashboard(client, more, monkeypatch):
    monkeypatch.setattr(workflows_repository, "get_workflow", lambda db, id_, org: (
        SimpleNamespace(id=id_, name="Leave") if org == MINE and id_ == 2 else None))
    url = "/dashboards/ready-made/workflows/2"
    for token, people in ((who(5, "dashboards:read", "workflows:read"), False),
                          (who(5, "dashboards:read", "workflows:read", "employees:read"), True)):
        res = client.get(url, headers=token)
        assert res.status_code == 200, res.text
        definition = res.json()["definition"]
        fields = json.dumps(definition)
        assert ("assignee" in fields) is people and "task_hours" in fields and "missed" in fields
        # every one of them can be saved and drawn
        for w in definition["widgets"]:
            reader = SimpleNamespace(permissions=["workflows:read", "employees:read"], is_admin=True, organisation_id=MINE, id=5, assigned_unit_ids=[])
            opened = others.open_source(None, reader, others._MODELS[w["chart"]["query"]["source"]["type"]](**w["chart"]["query"]["source"]))
            parsed = service.Chart.model_validate(w["chart"])
            rows.compile_rows(parsed.query, opened.rows)
            service._ensure_shape(parsed, opened.fields, "chart")
    assert client.get(url, headers=who(5, "dashboards:read")).status_code == 404
    assert client.get(url, headers=OTHER_ADMIN).status_code == 404
    assert client.get("/dashboards/ready-made/workflows/2", headers=who(5, "workflows:read")).status_code == 403


# --- the migration ----------------------------------------------------------------------------


def test_the_migration_keeps_old_dashboards_open_and_protects_the_tables():
    up = render("upgrade", "4f5a6b7c8d9e", "5a6b7c8d9e0f")
    assert "ADD COLUMN visibility VARCHAR(16) DEFAULT 'data' NOT NULL" in up
    assert up.index("DEFAULT 'data'") < up.index("SET DEFAULT 'private'")
    for table in ("dashboard_shares", "calculated_measures"):
        assert f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY" in up and f"ON public.{table} TO cx_app" in up
    assert "DROP TABLE dashboard_shares" in render("downgrade", "5a6b7c8d9e0f", "4f5a6b7c8d9e")


def test_drill_through_still_reads_after_a_subscription_ends():
    assert policy.is_read_only_request("POST", "/dashboards/records")
    assert not policy.is_read_only_request("POST", "/dashboards/measures")
    assert not policy.is_read_only_request("PUT", "/dashboards/1/sharing")
