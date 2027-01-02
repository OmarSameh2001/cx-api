"""E3.8: the dashboards API: who sees which forms' responses, what is hidden in
a dashboard two people share, and what a chart's answer holds."""

import copy
import json
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError

from modules.audit.model import AuditEvent
from modules.calendars import repository as calendars_repository
from modules.dashboards import repository, service
from modules.dashboards.dto import FilterValue
from modules.dashboards.model import Dashboard, SavedQuery
from modules.employees import repository as employees_repository
from modules.forms import repository as forms_repository
from modules.forms.model import FormField
from modules.results import service as results_service
from modules.results.dto import FilterOption, FilterOptions
from modules.roles.permissions import DEFAULT_ROLES, PermissionKey
from modules.schemas import service as schemas
from modules.schemas.dto import Dashboard as DashboardDocument, Query
from modules.subscriptions import policy
from modules.units import repository as units_repository
from tests.conftest import employee_token, make_form, republish
from tests.test_rls import render

MINE, OTHER = 10, 20
ALL = ["dashboards:read", "dashboards:update", "dashboards:delete"]
NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)
PG = postgresql.dialect()


def who(id, *permissions, organisation_id=MINE, **more):
    return employee_token(id=id, organisation_id=organisation_id, permissions=permissions or ALL, **more)


ADMIN = who(90, is_admin=True)
REVIEWER = who(91, *ALL, "submissions:read", unit_id=31, assigned_unit_ids=[32])
# holds every dashboards permission, and made form 7 (AUTHOR) or nothing (NOBODY)
AUTHOR, NOBODY = who(1), who(92)
OTHER_ADMIN = who(99, organisation_id=OTHER, is_admin=True)


def survey(id, organisation_id, created_by, name, **overrides):
    form = make_form(published=False, id=id, organisation_id=organisation_id, created_by=created_by, name=name,
                     type="questionnaire", sections=None, max_attempts=None, time_limit_minutes=None, **overrides)
    kinds = [
        ("one", "single_choice", ["Good", "Bad"], {"allow_other": True}), ("many", "multi_choice", ["Price", "Staff"], None),
        ("scale", "scale", ["Low", "High"], None), ("price", "currency", None, None), ("said", "long_text", None, None),
        ("mail", "email", None, None), ("scan", "file", None, None), ("day", "date", None, None),
        ("city", "lookup", None, None),
    ]
    form.fields = [
        FormField(id=id * 100 + i, key=f"{key}{id}", question=f"{name}: {key}?", type=t, options=options, order=i,
                  is_required=False, score_weight=0, config=config)
        for i, (key, t, options, config) in enumerate(kinds)
    ]
    republish(form)
    return form


@pytest.fixture
def world(monkeypatch):
    """Forms 7 and 9 are ours, made by employees 1 and 3; 8 is another
    organisation's. The dashboards and saved queries are kept in memory, with
    the repository's own scoping."""
    w = SimpleNamespace(
        forms={7: survey(7, MINE, 1, "Visit"), 9: survey(9, MINE, 3, "Leaving"), 8: survey(8, OTHER, 99, "Theirs")},
        dashboards={}, queries={}, saved_sources=[], statements=[], rows=[], timeouts=[], listed=[],
        offered=[("one7", ["Good", "Bad"], {"allow_other": True}), ("one7", ["Fine"], None), ("many7", ["Price", "Staff"], None)],
    )

    def made_by(db, form_ids, organisation_id, employee_id):
        return {i for i in form_ids if i in w.forms and w.forms[i].organisation_id == organisation_id
                and w.forms[i].created_by == employee_id}

    def run_chart(db, statement, *, timeout_ms):
        w.statements.append(statement.compile(dialect=PG))
        w.timeouts.append(timeout_ms)
        return copy.deepcopy(w.rows)

    def add(db, row):
        store = w.dashboards if isinstance(row, Dashboard) else w.queries
        row.id = len(store) + 1
        row.created_at = row.updated_at = NOW
        store[row.id] = row
        return row

    def mine(rows, organisation_id, employee_id, everything, forms_of):
        return [r for r in rows if r.organisation_id == organisation_id and (
            everything or r.created_by == employee_id or made_by(None, forms_of(r), organisation_id, employee_id))]

    def list_dashboards(db, organisation_id, *, employee_id, everything, q, limit, offset, keys=(), is_admin=False):
        w.listed.append((organisation_id, employee_id, everything, q, limit, offset))
        rows = mine(w.dashboards.values(), organisation_id, employee_id, everything, lambda r: r.form_ids)
        return rows, len(rows)

    def list_queries(db, organisation_id, *, employee_id, everything, form_id, keys=(), source_key=None):
        rows = mine(w.queries.values(), organisation_id, employee_id, everything, lambda r: [r.form_id])
        return [r for r in rows if form_id in (None, r.form_id)]

    def scoped(store):
        def get(db, id_, organisation_id, **_):
            row = store.get(id_)
            return row if row is not None and row.organisation_id == organisation_id else None
        return get

    monkeypatch.setattr(forms_repository, "get_form", lambda db, form_id: w.forms.get(form_id))
    monkeypatch.setattr(calendars_repository, "get", lambda db, organisation_id: None)
    monkeypatch.setattr(repository, "offered_choices", lambda db, form_id, organisation_id: w.offered if form_id == 7 else [])
    monkeypatch.setattr(repository, "forms_created_by", made_by)
    monkeypatch.setattr(repository, "run_chart", run_chart)
    monkeypatch.setattr(repository, "save_source", lambda db, *args: w.saved_sources.append(args))
    monkeypatch.setattr(repository, "add", add)
    monkeypatch.setattr(repository, "delete",
                        lambda db, row: (w.dashboards if isinstance(row, Dashboard) else w.queries).pop(row.id))
    monkeypatch.setattr(repository, "list_dashboards", list_dashboards)
    monkeypatch.setattr(repository, "list_queries", list_queries)
    monkeypatch.setattr(repository, "get_dashboard", scoped(w.dashboards))
    monkeypatch.setattr(repository, "get_query", scoped(w.queries))
    monkeypatch.setattr(units_repository, "names_in_organisation",
                        lambda db, ids, organisation_id, **_: {i: f"Unit {i}" for i in ids if organisation_id == MINE})
    monkeypatch.setattr(employees_repository, "names_in_organisation",
                        lambda db, ids, organisation_id, **_: {i: f"Person {i}" for i in ids if organisation_id == MINE})
    # unit 31 has 33 under it
    monkeypatch.setattr(units_repository, "descendants_in_organisation",
                        lambda db, ids, organisation_id: set(ids) | ({33} if 31 in ids else set()))
    return w


def q(form_id=7, **parts):
    return {"source": {"type": "form", "form_id": form_id}, "measures": [{"name": "n", "agg": "count"}], **parts}


def by(*names, **more):
    return [{"field": name, **more} for name in names]


def chart(form_id=7, type="bar", title="", **parts):
    parts = parts or {"dimensions": by("status")}
    return {"type": type, "title": title, "query": q(form_id, **parts)}


def widget(id, *args, x=0, y=0, w=6, h=4, **more):
    return {"id": id, "chart": chart(*args, **more), "x": x, "y": y, "w": w, "h": h}


def ask(client, token, query=None, filters=(), **headers):
    return client.post("/dashboards/query", headers={**token, **headers}, json={
        "query": query or q(), "filters": list(filters)})


def create(client, *widgets, token=ADMIN, filters=(), **more):
    res = client.post("/dashboards", headers=token, json={
        "name": "Main", "definition": {"widgets": list(widgets), "filters": list(filters)}, **more})
    assert res.status_code == 201, res.text
    return res.json()


def error_of(res):
    return res.status_code, res.json().get("error")


def held(statement) -> list:
    return list(statement.params.values())


# --- permissions -------------------------------------------------------------------


def test_the_admin_role_starts_with_them_and_the_manager_role_with_reading():
    assert [a for r, a in PermissionKey.all_pairs() if r == "dashboards"] == ["read", "update", "delete"]
    for name, _, keys in DEFAULT_ROLES:
        mine = None if keys is None else [a for r, a in keys if r == "dashboards"]
        assert mine == {"admin": None, "manager": ["read"], "agent": []}[name]


def test_reading_dashboards_does_not_mean_changing_them(client, world):
    create(client, widget("a"))
    reader = who(90, "dashboards:read", is_admin=True)
    shown = client.get("/dashboards/1", headers=reader).json()
    assert (shown["can_edit"], shown["can_delete"]) == (False, False)
    for method, path, body in (
        ("POST", "/dashboards", {"name": "x"}), ("PATCH", "/dashboards/1", {"name": "x"}), ("DELETE", "/dashboards/1", None),
        ("POST", "/dashboards/queries", {"name": "x", "definition": chart()}), ("DELETE", "/dashboards/queries/1", None),
    ):
        res = client.request(method, path, headers={**reader, "If-Match": shown["etag"]}, json=body)
        assert res.status_code == 403, path


# --- whose responses ---------------------------------------------------------------


@pytest.mark.parametrize("token, units, scope", [
    (ADMIN, None, "organisation"), (AUTHOR, None, "organisation"), (REVIEWER, [31, 32], "units"),
    (who(91, "dashboards:read", "submissions:view", unit_id=31), [31], "units"),
], ids=["admin", "the form's creator", "reviewer", "submissions:view"])
def test_the_token_decides_the_units(client, world, token, units, scope):
    res = ask(client, token)
    assert res.status_code == 200 and res.json()["scope"] == scope
    [statement] = world.statements
    lists = [v for v in held(statement) if isinstance(v, list) and not isinstance(v[0], str)]
    assert lists == ([units] if units else [])
    assert {v for k, v in statement.params.items() if k.startswith("organisation_id")} == {MINE}


def test_a_creator_is_only_one_for_their_own_form(client, world):
    author = who(1, "dashboards:read", "submissions:read", unit_id=31)
    assert ask(client, author, q(7)).json()["scope"] == "organisation"
    assert ask(client, author, q(9)).json()["scope"] == "units"


def test_no_units_means_no_rows_and_no_query(client, world):
    res = ask(client, who(91, "dashboards:read", "submissions:read"), q(dimensions=by("unit")))
    assert res.status_code == 200 and world.statements == []
    assert (res.json()["rows"], res.json()["truncated"], res.json()["scope"]) == ([], False, "units")
    # units that aren't theirs leave none either
    res = ask(client, REVIEWER, filters=[{"dimension": "unit", "values": [77]}])
    assert res.json()["rows"] == [] and world.statements == []


def test_dashboards_permissions_alone_show_no_responses(client, world):
    for res in (
        ask(client, NOBODY), client.get("/dashboards/sources/forms/7", headers=NOBODY),
        client.get("/dashboards/ready-made/7", headers=NOBODY),
    ):
        assert error_of(res) == (403, "results.view_denied")
    for res in (
        client.post("/dashboards", headers=NOBODY, json={"name": "x", "definition": {"widgets": [widget("a")]}}),
        client.post("/dashboards/queries", headers=NOBODY, json={"name": "x", "definition": chart()}),
    ):
        assert error_of(res) == (422, "dashboards.form_unavailable")
    assert not world.statements and not world.dashboards and not world.queries and not world.saved_sources


# --- other organisations -----------------------------------------------------------


@pytest.mark.parametrize("token", [ADMIN, REVIEWER, AUTHOR, NOBODY])
def test_another_organisation_s_form_is_one_that_doesn_t_exist(client, world, token):
    def answers(form_id):
        return [
            ask(client, token, q(form_id)), client.get(f"/dashboards/sources/forms/{form_id}", headers=token),
            client.get(f"/dashboards/ready-made/{form_id}", headers=token),
        ]
    for theirs, missing in zip(answers(8), answers(12345)):
        assert error_of(theirs) == (404, "forms.not_found") and theirs.json() == missing.json()
    assert not world.statements


def test_a_form_that_can_t_be_charted_is_said_the_same_way_whatever_the_reason(client, world):
    def saved(form_id):
        return [
            client.post("/dashboards", headers=AUTHOR, json={"name": "x", "definition": {
                "widgets": [widget("a", 7), widget("b", form_id, y=4)]}}),
            client.post("/dashboards/queries", headers=AUTHOR, json={"name": "x", "definition": chart(form_id)}),
        ]

    # AUTHOR can't see form 9, form 8 is another organisation's and there is no 12345
    in_dashboards, in_queries = zip(saved(9), saved(8), saved(12345))
    for answers, path in ((in_dashboards, "definition.widgets[1].chart"), (in_queries, "definition")):
        assert [error_of(res) for res in answers] == [(422, "dashboards.form_unavailable")] * 3
        assert answers[0].json() == answers[1].json() == answers[2].json()
        assert f"({path}.query.source.form_id)" in answers[0].json()["detail"]
    assert not world.statements and not world.dashboards and not world.queries and not world.saved_sources


def test_another_organisation_s_dashboards_and_queries_are_404(client, db, world):
    made = create(client, widget("a"))
    client.post("/dashboards/queries", headers=ADMIN, json={"name": "Kept", "definition": chart()})
    commits = db.commits
    for method, path, body in (
        ("GET", "/dashboards/{}", None), ("PATCH", "/dashboards/{}", {"name": "x"}), ("DELETE", "/dashboards/{}", None),
        ("DELETE", "/dashboards/queries/{}", None),
    ):
        headers = {**OTHER_ADMIN, "If-Match": made["etag"]}
        theirs, missing = (client.request(method, path.format(i), headers=headers, json=body) for i in (1, 999))
        assert theirs.status_code == missing.status_code == 404 and theirs.json() == missing.json()
    assert client.get("/dashboards", headers=OTHER_ADMIN).json()["total"] == 0
    assert client.get("/dashboards/queries", headers=OTHER_ADMIN).json() == {"items": []}
    assert client.get("/dashboards/queries?form_id=7", headers=OTHER_ADMIN).json() == {"items": []}
    assert db.commits == commits and world.dashboards[1].name == "Main" and 1 in world.queries
    # nothing in a request can name an organisation
    res = client.post("/dashboards", headers=ADMIN, json={"name": "x", "organisation_id": OTHER})
    assert res.status_code == 422


# --- sources -----------------------------------------------------------------------


def test_the_sources_are_the_forms_the_caller_can_see(client, monkeypatch, world):
    asked = []
    monkeypatch.setattr(repository, "list_forms", lambda db, org, **kw: asked.append((org, kw)) or [(7, "Visit")])
    for token in (ADMIN, REVIEWER, AUTHOR):
        assert client.get("/dashboards/sources", headers=token).json() == {
            "items": [{"form_id": 7, "name": "Visit"}], "others": []}
    assert asked == [(MINE, {"created_by": None}), (MINE, {"created_by": None}), (MINE, {"created_by": 1})]


def test_a_source_s_fields(client, world):
    res = client.get("/dashboards/sources/forms/7", headers=REVIEWER).json()
    fields = {f["field"]: f for f in res["fields"]}
    assert (res["form_id"], res["name"]) == (7, "Visit")
    assert list(fields) == [
        "submitted_at", "unit", "branch", "employee", "status", "score", "decision_hours",
        "answers.one7", "answers.many7", "answers.scale7", "answers.price7", "answers.day7", "answers.city7",
    ]
    assert fields["answers.one7"] == {
        "field": "answers.one7", "label": "Visit: one?", "type": "choice", "dimension": True, "measure": False,
        "multiple": False, "question_type": "single_choice",
        "options": [{"value": "Good", "label": "Good"}, {"value": "Bad", "label": "Bad"},
                    {"value": "__other__", "label": "Other answers"}],
    }
    assert (fields["score"]["dimension"], fields["score"]["measure"], fields["score"]["label"]) == (False, True, "")


@pytest.mark.parametrize("name", ["said7", "mail7", "scan7"])
def test_a_written_answer_is_like_a_field_that_doesn_t_exist(client, world, name):
    def refusals(field):
        return [ask(client, ADMIN, query).json() for query in (
            q(dimensions=by(field)), q(measures=[{"name": "n", "agg": "count", "field": field}]),
            q(filters={"==": [{"var": field}, "a@b.co"]}),
        )]
    assert refusals(f"answers.{name}") == refusals("answers.nothing")
    assert {r["error"] for r in refusals(f"answers.{name}")} == {"dashboards.unknown_field"}
    # a global filter on it is passed over, and not said to apply
    res = ask(client, ADMIN, filters=[{"dimension": f"answers.{name}", "values": ["a@b.co"]}])
    assert res.status_code == 200 and res.json()["applied_filters"] == []
    assert "a@b.co" not in str(held(world.statements[-1]))


# --- the answer --------------------------------------------------------------------


def test_the_columns_rows_and_names_of_an_answer(client, world):
    world.rows = [
        {"d0": "Good", "d1": 31, "d2": 5, "m0": 3, "m1": 4.5}, {"d0": "__other__", "d1": None, "d2": None, "m0": 1, "m1": None},
    ]
    res = ask(client, ADMIN, q(
        dimensions=[{"field": "answers.one7"}, {"field": "unit"}, {"field": "employee", "label": "Whom"}],
        measures=[{"name": "n", "agg": "count"}, {"name": "mean", "agg": "avg", "field": "answers.scale7"}],
    ))
    assert res.json() == {
        "columns": [
            {"key": "answers.one7", "kind": "dimension", "type": "choice", "bucket": None, "label": "Visit: one?",
             "options": [{"value": "Good", "label": "Good"}, {"value": "Bad", "label": "Bad"},
                         {"value": "__other__", "label": "Other answers"}]},
            {"key": "unit", "kind": "dimension", "type": "unit", "bucket": None, "label": "", "options": None},
            {"key": "employee", "kind": "dimension", "type": "employee", "bucket": None, "label": "Whom", "options": None},
            {"key": "n", "kind": "measure", "type": "number", "bucket": None, "label": "", "options": None},
            {"key": "mean", "kind": "measure", "type": "number", "bucket": None, "label": "Visit: scale?", "options": None},
        ],
        "rows": [
            {"answers.one7": "Good", "unit": 31, "employee": 5, "n": 3, "mean": 4.5},
            {"answers.one7": "__other__", "unit": None, "employee": None, "n": 1, "mean": None},
        ],
        "labels": {"unit": {"31": "Unit 31"}, "employee": {"5": "Person 5"}},
        "truncated": False, "scope": "organisation", "timezone": "Africa/Cairo", "applied_filters": [],
    }
    assert world.timeouts == [10000]


def test_dates_lookups_and_an_other_nobody_offers_now(client, world):
    world.rows = [{"d0": date(2026, 12, 21), "d1": "EG", "d2": "__other__", "m0": 2}]
    res = ask(client, ADMIN, q(dimensions=[
        {"field": "submitted_at", "bucket": "week"}, *by("answers.city7", "answers.many7")]), **{"Accept-Language": "ar"})
    first, city, many, _ = res.json()["columns"]
    assert res.json()["rows"][0]["submitted_at"] == "2026-12-21" and first["bucket"] == "week"
    assert city["options"] == [{"value": "EG", "label": "مصر"}]
    assert many["options"][-1] == {"value": "__other__", "label": "إجابات أخرى"}


def test_more_rows_than_the_limit_are_said_to_be(client, world):
    world.rows = [{"d0": s, "m0": 1} for s in ("late", "submitted")]
    res = ask(client, ADMIN, q(dimensions=by("status"), limit=1)).json()
    assert (len(res["rows"]), res["truncated"]) == (1, True)
    assert ask(client, ADMIN, q(dimensions=by("status"), limit=2)).json()["truncated"] is False
    assert ask(client, ADMIN, q(limit=10_001)).status_code == 422


# --- global filters ----------------------------------------------------------------


def test_a_unit_filter_only_narrows_the_caller_s_units(client, world):
    def lists(statement):
        return [v for v in held(statement) if isinstance(v, list) and all(isinstance(i, int) for i in v)]

    wanted = [{"dimension": "unit", "values": [31, 77]}]
    # the caller's limit stays whole, and the filter is a condition beside it
    ask(client, REVIEWER, filters=wanted)
    assert lists(world.statements[0]) == [[31, 32], [31, 33, 77]]
    ask(client, ADMIN, filters=wanted)
    assert lists(world.statements[1]) == [[31, 33, 77]]
    # two of them must both hold
    ask(client, ADMIN, filters=[*wanted, {"dimension": "unit", "values": [77]}])
    assert lists(world.statements[2]) == [[31, 33, 77], [77]]


@pytest.mark.parametrize("query, filters", [
    (None, [{"dimension": "unit", "values": [31]}]), (None, [{"dimension": "branch", "values": [31]}]),
    (q(filters={"==": [{"var": "unit"}, 31]}), []), (q(filters={"not": {"in": [{"var": "branch"}, [31]]}}), []),
    (q(measures=[{"name": "n", "agg": "count", "field": "unit"}], dimensions=by("unit", "branch")), []),
])
def test_nothing_asked_of_an_anonymous_form_reaches_the_sender_s_unit(client, world, query, filters):
    """No question is an oracle for it. Which unit is shown is tested on the
    SQL itself (test_dashboard_compiler_e38)."""
    world.forms[7].settings = {"anonymous": True}
    assert ask(client, ADMIN, query, filters).status_code == 200
    inside, outside = " ".join(str(world.statements[0]).split()).split(" AS r", 1)
    # an admin has no limit, so the counted unit is read once: where a
    # response that may not tell it gives its subject's instead
    assert inside.count("FROM employees") == 1
    assert "THEN submissions.subject_unit_id ELSE coalesce(submissions.subject_unit_id," in inside
    assert not any(t in outside for t in ("submissions", "submission_values", "employees")) and "r.unit_id" in outside


def test_global_filters_apply_where_the_form_has_the_dimension(client, world):
    res = ask(client, REVIEWER, filters=[
        {"dimension": "submitted_at", "from": "2026-12-01", "to": "2026-12-31"}, {"dimension": "branch", "values": [31]},
        {"dimension": "employee", "values": [5]}, {"dimension": "status", "values": ["late"]},
        {"dimension": "answers.many7", "values": ["Price"]}, {"dimension": "answers.one9", "values": ["Good"]},
        {"dimension": "answers.price7", "values": [1]},
    ])
    assert res.json()["applied_filters"] == ["submitted_at", "branch", "employee", "status", "answers.many7"]
    values = held(world.statements[0])
    # both days whole, in Cairo
    assert {v.isoformat() for v in values if isinstance(v, datetime)} == {
        "2026-12-01T00:00:00+02:00", "2027-01-01T00:00:00+02:00"}
    assert [5] in values and ["late"] in values and ["Price"] in values and [31, 32] in values
    assert "Good" not in str([v for v in values if v != ["Bad", "Fine", "Good"]])


@pytest.mark.parametrize("wanted, code", [
    ({"dimension": "unit"}, None), ({"dimension": "unit", "values": []}, None),
    ({"dimension": "unit", "values": [1], "from": "2026-01-01"}, None), ({"dimension": "submitted_at", "values": ["x"]}, None),
    ({"dimension": "submitted_at", "from": "0001-01-01"}, None), ({"dimension": "submitted_at", "to": "soon"}, None),
    ({"dimension": "unit); DROP", "values": [1]}, None), ({"dimension": "status", "values": ["late"] * 201}, None),
    ({"dimension": "unit", "values": ["31"]}, "dashboards.filter_unsupported"),
    ({"dimension": "unit", "values": [{"var": "unit"}]}, "dashboards.filter_unsupported"),
    ({"dimension": "employee", "values": [True]}, "dashboards.filter_unsupported"),
    ({"dimension": "answers.one7", "values": [["Good"]]}, "dashboards.filter_unsupported"),
    ({"dimension": "answers.scale7", "values": ["5"]}, "dashboards.filter_unsupported"),
])
def test_a_filter_with_a_value_that_can_t_be_is_refused(client, world, wanted, code):
    res = ask(client, ADMIN, filters=[wanted])
    assert error_of(res) == (422, code or "validation.invalid_request") and world.statements == []


def test_at_most_ten_filters(client, world):
    one = {"dimension": "status", "values": ["late"]}
    assert ask(client, ADMIN, filters=[one] * 10).status_code == 200
    assert ask(client, ADMIN, filters=[one] * 11).status_code == 422


def test_injection_through_a_request_ends_as_a_parameter_or_a_422(client, world):
    evil = "x'); DROP TABLE forms; --"
    res = ask(client, ADMIN, q(
        dimensions=[{"field": "answers.one7", "label": evil}], filters={"!=": [{"var": "answers.one7"}, evil]},
        measures=[{"name": "n", "agg": "count", "label": evil}],
    ), [{"dimension": "answers.one7", "values": [evil]}])
    assert res.status_code == 200 and "DROP" not in str(world.statements[0]) and evil in str(held(world.statements[0]))
    for query in (
        q(dimensions=by(evil)), q(measures=[{"name": evil, "agg": "count"}]), q(sort=[{"by": evil}]),
        q(filters={"==": [{"var": evil}, 1]}), q(filters={evil: [1]}), q(dimensions=[{"field": "unit", "bucket": evil}]),
        q(filters={"==": [{"var": "status"}, "a\u0000"]}),
    ):
        res = ask(client, ADMIN, query)
        assert res.status_code == 422 and res.json()["error"] in ("validation.invalid_request", "dashboards.unknown_field")
    assert len(world.statements) == 1


# --- limits ------------------------------------------------------------------------


def test_a_slow_query_says_so_after_a_rollback(client, db, monkeypatch, world):
    def failing(pgcode):
        def run(*_, **__):
            raise OperationalError("SELECT", {}, type("E", (Exception,), {"pgcode": pgcode})())
        return run

    monkeypatch.setattr(repository, "run_chart", failing("57014"))
    res = ask(client, ADMIN, **{"Accept-Language": "ar"})
    assert error_of(res) == (504, "dashboards.query_timeout") and "استغرق" in res.json()["detail"]
    assert (db.rollbacks, db.commits) == (1, 0)
    # another failure isn't called one
    monkeypatch.setattr(repository, "run_chart", failing("08006"))
    with pytest.raises(OperationalError):
        ask(client, ADMIN)
    assert db.rollbacks == 2


def test_queries_are_limited_per_person(client, world):
    for _ in range(300):
        assert ask(client, ADMIN).status_code == 200
    assert ask(client, ADMIN).status_code == 429
    assert ask(client, REVIEWER).status_code == 200


def test_an_ended_subscription_still_reads_its_charts():
    assert policy.is_read_only_request("POST", "/dashboards/query")
    for method, path in (("POST", "/dashboards"), ("PATCH", "/dashboards/1"), ("DELETE", "/dashboards/1"),
                         ("POST", "/dashboards/queries"), ("DELETE", "/dashboards/queries/1")):
        assert not policy.is_read_only_request(method, path)


def key(**changes):
    query = Query.model_validate(changes.pop("query", q(dimensions=by("status"))))
    filters = [FilterValue.model_validate(f) for f in changes.pop("filters", [])]
    return service.query_key(**{
        "organisation_id": MINE, "unit_ids": {31, 32}, "form_id": 7, "form_version_id": 701, "timezone": "UTC",
        "attempt_policy": "all", "anonymous": False,
        "query": query, "filters": filters, **changes})


def test_a_query_key_is_never_shared_by_different_units():
    same = key()
    assert same == key(unit_ids=[32, 31])  # a set has no order
    different = [
        key(**c) for c in (
            {"unit_ids": None}, {"unit_ids": set()}, {"unit_ids": {31}}, {"unit_ids": {3132}}, {"unit_ids": {31, 32, 33}},
            {"organisation_id": OTHER}, {"form_id": 9}, {"form_version_id": 702}, {"form_version_id": None},
            {"attempt_policy": "best"}, {"anonymous": True}, {"timezone": "Africa/Cairo"}, {"query": q(dimensions=by("unit"))}, {"query": q(dimensions=by("status"), limit=5)},
            {"filters": [{"dimension": "status", "values": ["late"]}]},
            {"filters": [{"dimension": "submitted_at", "from": "2026-01-01"}]},
            {"filters": [{"dimension": "submitted_at", "to": "2026-01-01"}]},
        )
    ]
    assert len({same, *different}) == len(different) + 1
    filters = [{"dimension": "unit", "values": [1, 2]}, {"dimension": "status", "values": ["late"]}]
    assert key(filters=filters) == key(filters=[filters[1], {"dimension": "unit", "values": [2, 1]}])
    # defaults left out are the same query
    assert key(query=q(dimensions=by("status"), limit=1000, sort=[])) == same


# --- a dashboard two people share --------------------------------------------------


@pytest.fixture
def shared(client, world):
    """Widget a is on form 7, which AUTHOR made; b on form 9, which they can't see."""
    return create(
        client, widget("a", 7, title="Visits"),
        widget("b", 9, title="Reasons for leaving", y=4, dimensions=by("answers.one9"),
               filters={"==": [{"var": "answers.one9"}, "Bad"]}),
        filters=[{"id": "f1", "dimension": "unit", "label": "Leavers' site"}, {"id": "f2", "dimension": "answers.one7", "label": "Rating"},
                 {"id": "f3", "dimension": "answers.one9", "label": "Why they left"}],
    )


def test_a_widget_on_a_form_the_caller_can_t_see_is_only_a_place(client, world, shared):
    for token in (ADMIN, REVIEWER):
        whole = client.get("/dashboards/1", headers=token).json()
        assert whole["definition"] == shared["definition"] and (whole["can_edit"], whole["can_delete"]) == (True, True)
    res = client.get("/dashboards/1", headers=AUTHOR)
    shown = res.json()
    first, second = shown["definition"]["widgets"]
    assert first == shared["definition"]["widgets"][0]
    assert second == {"id": "b", "x": 0, "y": 4, "w": 6, "h": 4, "locked": True}
    assert shown["definition"]["filters"] == [
        {"id": "f1", "dimension": "unit", "label": ""}, {"id": "f2", "dimension": "answers.one7", "label": ""}]
    assert (shown["can_edit"], shown["can_delete"]) == (False, False)
    for hidden in ("one9", "eaving", "Why", "Bad", "form_ids", shared["etag"]):
        assert hidden not in res.text
    # what is hidden can't be worked out from the etag either
    world.dashboards[1].definition["widgets"][1]["chart"]["title"] = "Something else"
    assert client.get("/dashboards/1", headers=AUTHOR).json()["etag"] == shown["etag"]


def test_no_label_written_for_a_hidden_form_is_shown(client, world):
    """A copy of a form has the same question keys, so a filter made for the
    hidden one can be on a question of the form the caller sees."""
    world.forms[9].fields[0].key = "one7"
    republish(world.forms[9])
    create(client, widget("a", 7), widget("b", 9, y=4, dimensions=by("answers.one7")),
           filters=[{"id": "f", "dimension": "answers.one7", "label": "Reason for being fired"}])
    res = client.get("/dashboards/1", headers=AUTHOR)
    assert res.json()["definition"]["filters"] == [{"id": "f", "dimension": "answers.one7", "label": ""}]
    assert "fired" not in res.text and "fired" in client.get("/dashboards/1", headers=REVIEWER).text
    # nor does the etag change with it
    world.dashboards[1].definition["filters"][0]["label"] = "Something else"
    assert client.get("/dashboards/1", headers=AUTHOR).json()["etag"] == res.json()["etag"]


def test_a_filter_left_from_a_widget_since_removed_stays_hidden(client, world, shared):
    definition = copy.deepcopy(shared["definition"])
    del definition["widgets"][1]
    res = client.patch("/dashboards/1", headers={**ADMIN, "If-Match": shared["etag"]}, json={"definition": definition})
    assert res.status_code == 200 and world.dashboards[1].form_ids == [7]
    shown = client.get("/dashboards/1", headers=AUTHOR).json()
    assert [f["id"] for f in shown["definition"]["filters"]] == ["f1", "f2"] and shown["can_edit"] is True
    # and what they were shown is enough to change it
    res = client.patch("/dashboards/1", headers={**AUTHOR, "If-Match": shown["etag"]}, json={"name": "Ours"})
    assert res.status_code == 200 and world.dashboards[1].name == "Ours"


def test_nobody_replaces_or_deletes_what_is_hidden_from_them(client, db, world, shared):
    commits, before = db.commits, copy.deepcopy(world.dashboards[1].definition)
    etag = client.get("/dashboards/1", headers=AUTHOR).json()["etag"]
    for method, body in (("PATCH", {"name": "x"}), ("PATCH", {"definition": {"widgets": []}}), ("DELETE", None)):
        res = client.request(method, "/dashboards/1", headers={**AUTHOR, "If-Match": etag}, json=body)
        assert error_of(res) == (403, "dashboards.hidden_widgets")
    assert db.commits == commits and world.dashboards[1].definition == before


def test_whoever_made_a_dashboard_may_delete_it_whatever_is_hidden(client, world, shared):
    # they can't see its forms any more, or the forms are gone
    world.dashboards[1].created_by = 92
    shown = client.get("/dashboards/1", headers=NOBODY).json()
    assert all(w.get("locked") for w in shown["definition"]["widgets"])
    assert (shown["can_edit"], shown["can_delete"]) == (False, True)
    [item] = client.get("/dashboards", headers=NOBODY).json()["items"]
    assert (item["can_edit"], item["can_delete"], item["widget_count"]) == (False, True, 0)
    res = client.patch("/dashboards/1", headers={**NOBODY, "If-Match": shown["etag"]}, json={"name": "x"})
    assert error_of(res) == (403, "dashboards.hidden_widgets")
    # it still takes the permission
    assert client.delete("/dashboards/1", headers=who(92, "dashboards:read", "dashboards:update")).status_code == 403
    assert client.delete("/dashboards/1", headers=NOBODY).status_code == 204 and world.dashboards == {}


def test_a_dashboard_with_nothing_to_see_is_404(client, world, shared):
    missing = client.get("/dashboards/999", headers=NOBODY)
    for method in ("GET", "PATCH", "DELETE"):
        res = client.request(method, "/dashboards/1", headers=NOBODY, json={} if method == "PATCH" else None)
        assert res.status_code == 404 and res.json() == missing.json()


def test_an_empty_dashboard_is_seen_by_its_creator_and_reviewers(client, world):
    create(client, token=NOBODY)
    seen = {name: client.get("/dashboards/1", headers=token).status_code
            for name, token in (("creator", NOBODY), ("admin", ADMIN), ("reviewer", REVIEWER), ("author", AUTHOR))}
    assert seen == {"creator": 200, "admin": 200, "reviewer": 200, "author": 404}


def test_the_list_holds_and_counts_only_what_is_seen(client, world, shared):
    def listed(token):
        res = client.get("/dashboards?q=Ma&limit=10", headers=token).json()
        return res["total"], [(d["widget_count"], d["created_by_me"], d["can_edit"], d["can_delete"]) for d in res["items"]]

    assert listed(ADMIN) == (1, [(2, True, True, True)])
    assert listed(REVIEWER) == (1, [(2, False, True, True)])
    assert listed(AUTHOR) == (1, [(1, False, False, False)])
    assert listed(NOBODY) == (0, [])
    assert world.listed == [(MINE, 90, True, "Ma", 10, 0), (MINE, 91, True, "Ma", 10, 0), (MINE, 1, False, "Ma", 10, 0),
                            (MINE, 92, False, "Ma", 10, 0)]


@pytest.mark.parametrize("which", ["dashboards", "queries"])
def test_the_lists_are_filtered_in_sql(which):
    ran = []

    class Db:
        def scalar(self, statement):
            ran.append(statement.compile(dialect=PG))
            return 0

        def scalars(self, statement):
            ran.append(statement.compile(dialect=PG))
            return []

    list_ = getattr(repository, f"list_{which}")
    list_(Db(), MINE, employee_id=5, everything=False)
    # the total is of the same rows
    assert len(ran) == (2 if which == "dashboards" else 1)
    for statement in ran:
        sql = " ".join(str(statement).split())
        assert "forms.created_by = " in sql and {v for k, v in statement.params.items() if "organisation" in k} == {MINE}
        assert [v for k, v in statement.params.items() if "created_by" in k] == [5, 5]
        assert ("ANY (dashboards.form_ids)" if which == "dashboards" else "saved_queries.form_id IN (SELECT forms.id") in sql
    ran.clear()
    list_(Db(), MINE, employee_id=5, everything=True)
    # every form's, and not those on other sources alone (E4.6)
    everything = "cardinality(dashboards.form_ids) > " if which == "dashboards" else "saved_queries.form_id IS NOT NULL"
    assert all("forms.created_by" not in str(s) and everything in str(s) and MINE in held(s) for s in ran)


# --- saving ------------------------------------------------------------------------


def test_saving_keeps_the_forms_and_what_they_were_made_of(client, world):
    made = create(client, widget("a", 9), widget("b", 7), widget("c", 7), description="  ")
    row = world.dashboards[1]
    assert (row.organisation_id, row.created_by, row.form_ids, row.description) == (MINE, 90, [7, 9], None)
    assert schemas.read(row.definition) and made["definition"] == row.definition
    assert [args[:2] for args in world.saved_sources] == [(MINE, 7), (MINE, 9)]
    snapshot = world.saved_sources[0][2]
    assert snapshot["form_version_id"] == 701 and snapshot["fields"][7] == {
        "key": "answers.one7", "type": "choice", "label": "Visit: one?"}
    # reading writes nothing
    client.get("/dashboards/1", headers=ADMIN)
    client.get("/dashboards/sources/forms/7", headers=ADMIN)
    ask(client, ADMIN)
    assert len(world.saved_sources) == 2


@pytest.mark.parametrize("bad, code, path", [
    (chart(dimensions=by("answers.gone")), "unknown_field", "query.dimensions[0]"),
    (chart(dimensions=by("answers.said7")), "unknown_field", "query.dimensions[0]"),
    (chart(dimensions=by("status"), filters={"==": [{"var": "score"}, "x"]}), "filter_unsupported", "query.filters.==[1]"),
    (chart(type="kpi", dimensions=by("status")), "chart_shape", ""),
    (chart(type="pie", dimensions=by("answers.many7")), "chart_shape", ""),
    (chart(type="pie", limit=5), "chart_shape", ""),
    (chart(type="line", dimensions=by("status")), "chart_shape", ""),
    (chart(type="line", dimensions=by("status", "submitted_at")), "chart_shape", ""),
    (chart(type="bar", limit=5), "chart_shape", ""),
    (chart(type="bar", dimensions=by("status", "unit", "branch")), "chart_shape", ""),
    (chart(type="bar", dimensions=by("status", "unit"), measures=[
        {"name": "n", "agg": "count"}, {"name": "s", "agg": "avg", "field": "score"}]), "chart_shape", ""),
])
def test_a_chart_that_couldn_t_be_drawn_isn_t_saved(client, world, bad, code, path):
    saved = client.post("/dashboards/queries", headers=ADMIN, json={"name": "x", "definition": bad})
    placed = client.post("/dashboards", headers=ADMIN, json={"name": "x", "definition": {
        "widgets": [widget("a"), {**widget("b", y=4), "chart": bad}]}})
    for res, where in ((saved, "definition"), (placed, "definition.widgets[1].chart")):
        assert error_of(res) == (422, f"dashboards.{code}")
        assert f"({where}{'.' + path if path else ''})" in res.json()["detail"]
    assert not world.dashboards and not world.queries and not world.saved_sources


@pytest.mark.parametrize("good", [
    chart(type="kpi", limit=1), chart(type="pie", dimensions=by("status")), chart(type="table", limit=5),
    chart(type="line", dimensions=by("submitted_at", "answers.many7")), chart(type="line", dimensions=by("answers.day7")),
    chart(type="bar", dimensions=by("status", "unit")),
])
def test_the_shapes_each_type_can_draw(client, world, good):
    assert client.post("/dashboards/queries", headers=ADMIN, json={"name": "x", "definition": good}).status_code == 201


def test_a_global_filter_names_a_dimension(client, world):
    for name, status in (("status", 201), ("answers.gone", 201), ("score", 422), ("email", 422)):
        res = client.post("/dashboards", headers=ADMIN, json={"name": "x", "definition": {
            "filters": [{"id": "f", "dimension": name}]}})
        assert res.status_code == status, name


def test_a_change_needs_the_dashboard_last_read(client, world):
    made = create(client, widget("a"), description="Old")

    def change(body, etag=made["etag"]):
        return client.patch("/dashboards/1", headers={**ADMIN, **({"If-Match": etag} if etag else {})}, json=body)

    assert error_of(change({"name": "New"}, None)) == (428, "dashboards.if_match_required")
    assert error_of(change({"name": "New"}, "*")) == (428, "dashboards.if_match_required")
    res = change({"name": "New"})
    assert res.status_code == 200 and res.json()["name"] == "New" and res.json()["description"] == "Old"
    assert error_of(change({"name": "Newer"})) == (409, "dashboards.changed")
    assert world.dashboards[1].name == "New"
    assert change({"name": None}, res.json()["etag"]).status_code == 422
    assert change({"definition": None}, res.json()["etag"]).status_code == 422
    emptied = change({"description": None, "definition": {"widgets": []}}, res.json()["etag"])
    assert emptied.json()["description"] is None and world.dashboards[1].form_ids == []


def test_the_dashboard_is_locked_before_it_is_changed(client, monkeypatch, world):
    made, asked = create(client, widget("a")), []
    get = repository.get_dashboard
    monkeypatch.setattr(repository, "get_dashboard", lambda *a, lock=False: asked.append(lock) or get(*a))
    client.get("/dashboards/1", headers=ADMIN)
    client.patch("/dashboards/1", headers={**ADMIN, "If-Match": made["etag"]}, json={"name": "New"})
    client.delete("/dashboards/1", headers=ADMIN)
    assert asked == [False, True, True] and world.dashboards == {}


def test_a_change_can_t_bring_in_a_form_the_caller_can_t_see(client, world):
    made = create(client, widget("a"), token=AUTHOR)
    for form_id in (9, 8):
        res = client.patch("/dashboards/1", headers={**AUTHOR, "If-Match": made["etag"]}, json={
            "definition": {"widgets": [widget("a", form_id)]}})
        assert error_of(res) == (422, "dashboards.form_unavailable") and world.dashboards[1].form_ids == [7]


# --- saved queries -----------------------------------------------------------------


def test_saved_queries_are_seen_and_deleted_like_the_rest(client, world):
    editor = who(1, "dashboards:read", "dashboards:update")
    for token, form_id in ((ADMIN, 7), (ADMIN, 9), (editor, 7)):
        res = client.post("/dashboards/queries", headers=token, json={"name": f"On {form_id}", "definition": chart(form_id)})
        assert res.status_code == 201 and res.json()["form_id"] == form_id and res.json()["can_delete"] is True

    def listed(token, tail=""):
        return [(i["id"], i["created_by_me"], i["can_delete"])
                for i in client.get(f"/dashboards/queries{tail}", headers=token).json()["items"]]

    assert listed(editor) == [(1, False, False), (3, True, True)]
    assert listed(REVIEWER, "?form_id=9") == [(2, False, True)]
    assert listed(NOBODY) == []
    assert error_of(client.delete("/dashboards/queries/1", headers=editor)) == (403, "dashboards.query_delete_denied")
    hidden, missing = (client.delete(f"/dashboards/queries/{i}", headers=editor) for i in (2, 99))
    assert error_of(hidden) == (404, "dashboards.query_not_found") and hidden.json() == missing.json()
    assert client.delete("/dashboards/queries/3", headers=editor).status_code == 204
    assert client.delete("/dashboards/queries/1", headers=ADMIN).status_code == 204
    assert list(world.queries) == [2]


# --- audit -------------------------------------------------------------------------


def test_the_audit_log_has_names_and_numbers_only(client, db, world, shared):
    res = client.patch("/dashboards/1", headers={**ADMIN, "If-Match": shared["etag"]}, json={"description": "Private note"})
    res = client.patch("/dashboards/1", headers={**ADMIN, "If-Match": res.json()["etag"]}, json={"name": "Renamed"})
    # nothing changes, nothing is logged
    client.patch("/dashboards/1", headers={**ADMIN, "If-Match": res.json()["etag"]}, json={"name": "Renamed"})
    client.delete("/dashboards/1", headers=ADMIN)
    client.post("/dashboards/queries", headers=ADMIN, json={"name": "Kept", "definition": chart(title="Secret title")})
    client.delete("/dashboards/queries/1", headers=ADMIN)
    events = [e for e in db.added if isinstance(e, AuditEvent)]
    assert [e.action for e in events] == [
        "dashboard.created", "dashboard.updated", "dashboard.updated", "dashboard.deleted",
        "saved_query.created", "saved_query.deleted",
    ]
    assert [e.data for e in events] == [
        {"title": "Main", "widgets": 2}, {"title": "Main", "widgets": 2}, {"title": "Renamed", "widgets": 2},
        {"title": "Renamed", "widgets": 2}, {"title": "Kept"}, {"title": "Kept"},
    ]
    assert {e.organisation_id for e in events} == {MINE}
    text = json.dumps([[e.data, e.changes] for e in events])
    for secret in ("Reasons", "Why", "Bad", "one9", "Private", "Secret"):
        assert secret not in text


# --- ready-made --------------------------------------------------------------------


@pytest.fixture
def found(monkeypatch, world):
    # its responses are from unit 31, which is no branch
    world.rows = [{"d0": 31, "d1": None, "m0": 4}]
    options = FilterOptions(units=[FilterOption(id=31, name="U")], branches=[], employees=[])
    monkeypatch.setattr(results_service, "filter_options", lambda db, *, employee, form_id: options)
    return options


def overlaps(widgets):
    cells = [(w["x"] + i, w["y"] + j) for w in widgets for i in range(w["w"]) for j in range(w["h"])]
    return len(cells) != len(set(cells))


def test_a_ready_made_dashboard_charts_every_question_it_can(client, world, found):
    res = client.get("/dashboards/ready-made/7", headers={**REVIEWER, "Accept-Language": "ar"}).json()
    widgets = res["definition"]["widgets"]
    assert [(w["chart"]["type"], w["chart"]["title"]) for w in widgets] == [
        ("kpi", "عدد الردود"), ("kpi", "متوسط الوقت حتى القرار (بالساعات)"), ("line", "الردود بمرور الوقت"), ("bar", "الردود حسب الوحدة"),
        ("bar", "Visit: one?"), ("bar", "Visit: many?"), ("kpi", "Visit: scale?"), ("bar", "Visit: scale?"),
        ("kpi", "Visit: price?"), ("bar", "Visit: city?"),
    ]
    assert [f["dimension"] for f in res["definition"]["filters"]] == ["submitted_at", "unit"]
    assert not overlaps(widgets) and not world.saved_sources and not world.dashboards
    # asked within the caller's units
    assert [31, 32] in held(world.statements[0])
    world.rows = []
    # it passes the checks of a save, by the same caller
    create(client, token=REVIEWER, *widgets, filters=res["definition"]["filters"])
    for w in widgets:
        assert ask(client, REVIEWER, w["chart"]["query"], [{"dimension": "submitted_at", "from": "2026-01-01"}]).status_code == 200


def test_what_a_ready_made_one_has_depends_on_the_form(client, world, found):
    world.rows = [{"d0": 31, "d1": None, "m0": 4}, {"d0": 32, "d1": 32, "m0": 1}]
    form = world.forms[7]
    form.scoring = {"enabled": True}
    form.settings = {"subject": {"employee": "optional", "unit": "off"}}
    republish(form)
    definition = client.get("/dashboards/ready-made/7", headers=ADMIN).json()["definition"]
    titles = [w["chart"]["title"] for w in definition["widgets"]]
    assert titles[:6] == [
        "Number of responses", "Average final score", "Average time to a decision (hours)", "Responses over time",
        "Responses by branch", "Responses by employee"]
    assert [f["dimension"] for f in definition["filters"]] == ["submitted_at", "branch", "employee"]


def test_a_ready_made_one_has_no_unit_that_may_not_be_shown(client, world, found):
    """Results (`found`) knows the units an anonymous form's responses count
    under; a chart can show only the ones they are about, here none."""
    world.forms[7].settings = {"anonymous": True}
    world.rows = []
    definition = client.get("/dashboards/ready-made/7", headers=ADMIN).json()["definition"]
    assert "Responses by unit" not in [w["chart"]["title"] for w in definition["widgets"]]
    assert [f["dimension"] for f in definition["filters"]] == ["submitted_at"]
    # what it can be split by, then whether anything was decided
    statement, _ = world.statements
    assert "r.unit_id IS NOT NULL" in str(statement)
    # a caller with no units has none, without asking
    client.get("/dashboards/ready-made/7", headers=who(91, "dashboards:read", "submissions:read"))
    assert len(world.statements) == 2


def test_a_long_form_s_ready_made_dashboard_stops_at_thirty(client, world, found):
    form = world.forms[7]
    form.fields = [
        FormField(id=i, key=f"k{i}", question="Q " * 200, type=("scale", "single_choice", "number")[i % 3], order=i,
                  options=["A"], is_required=False, score_weight=0)
        for i in range(60)
    ]
    republish(form)
    definition = client.get("/dashboards/ready-made/7", headers=ADMIN).json()["definition"]
    assert len(definition["widgets"]) == 30 and not overlaps(definition["widgets"])
    assert DashboardDocument.model_validate(definition)
    create(client, *definition["widgets"])


# --- the migration -----------------------------------------------------------------


def test_the_migration_protects_the_tables_and_grants_admins_only():
    up, down = (render(d, *ends) for d, ends in (
        ("upgrade", ("4b5c6d7e8f9a", "5c6d7e8f9a0b")), ("downgrade", ("5c6d7e8f9a0b", "4b5c6d7e8f9a"))))
    for name in ("data_sources", "dashboards", "saved_queries"):
        assert f"ALTER TABLE public.{name} ENABLE ROW LEVEL SECURITY" in up
        assert f"CREATE POLICY cx_organisation ON public.{name} TO cx_app" in up
        assert f"DROP TABLE {name};" in down
    assert "SET LOCAL lock_timeout" in up and "WHERE r.is_system AND NOT EXISTS" in up
    assert "ALTER TABLE forms" not in up
    assert "DELETE FROM permissions WHERE resource = 'dashboards'" in down


def test_a_saved_query_and_a_dashboard_are_rows_of_one_organisation():
    for model in (Dashboard, SavedQuery):
        assert not model.__table__.c.organisation_id.nullable
