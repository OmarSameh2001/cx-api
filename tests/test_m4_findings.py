"""The findings of the reviews of E4.1 to E4.5: heavy work that stopped the app
for everyone (A), and privacy, lost data and stuck work (B)."""

import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

import db as database
from common import at_once
from common.errors import AppError
from common.services import rules
from modules.audit import chain
from modules.audit import repository as audit_repo
from modules.audit.model import AuditEvent
from modules.data_tables import spreadsheets
from modules.data_tables.model import DataTableRow
from modules.workflows import checks, simulator, sub_workflows
from modules.workflows.document import MAX_STARTED
from modules.workflows.model import WorkflowInstance, WorkflowTableRow
from tests.conftest import employee_token
from tests.test_form_steps_e41 import begin, desk  # noqa: F401  (a fixture)
from tests.test_sender_leaks_e37 import events, history, sql
from tests.test_simulator_e44 import ALL, branching, desktop, seen, simulated, step  # noqa: F401  (a fixture)
from tests.test_sub_workflows_e41 import BELOW, calls
from tests.test_workflow_checks_e33 import found, queries  # noqa: F401  (a fixture)
from tests.test_workflow_checks_e41 import calling, child, issue, line, live, started_by_another  # noqa: F401
from tests.test_workflow_failures_e41 import ask, ok, runs  # noqa: F401  (a fixture)
from tests.test_workflow_leaks_e41 import READ, log  # noqa: F401  (a fixture)
from tests.test_workflow_tables_e43 import (  # noqa: F401  (grid is a fixture)
    LEAVES, STAFF, act, another, erase, grid, held, insert, match, q, sources, start,
)
from tests.test_workflow_tasks_e35 import (  # noqa: F401
    HR, approval, asks, call, make_anonymous, office, person, someone, tasks,
)
from tests.workflow_world import ORG, document, node, straight, world  # noqa: F401  (a fixture)

XLSX = {"file": ("a.xlsx", b"x")}
# each heavy endpoint: its kind, the request, the controller that does the work, and the limit a minute
HEAVY = {
    "table export": ("export", "GET", "/data-tables/1/export", {}, "data_tables", "export_rows", "EXPORTS_PER_MINUTE"),
    "audit export": ("export", "GET", "/audit/export", {}, "audit", "export_events", "EXPORTS_PER_MINUTE"),
    "results export": ("export", "POST", "/results/export", {"json": {"form_id": 1}}, "results", "export",
                       "EXPORTS_PER_MINUTE"),
    "customer export": ("export", "GET", "/retention/customers/1/export", {}, "retention", "export_customer",
                        "EXPORTS_PER_MINUTE"),
    "table import": ("import", "POST", "/data-tables/1/import", {"files": XLSX}, "data_tables", "import_rows",
                     "IMPORTS_PER_MINUTE"),
    **{f"{kind} import": ("import", "POST", f"/{kind}/import", {"files": XLSX}, "imports", "run", "IMPORTS_PER_MINUTE")
       for kind in ("employees", "units", "customers")},
    "check": ("check", "POST", "/workflows/1/check", {}, "workflows", "check_workflow", "CHECKS_PER_MINUTE"),
    "publish": ("check", "POST", "/workflows/1/publish", {}, "workflows", "publish_workflow", "CHECKS_PER_MINUTE"),
    "affected": ("check", "GET", "/workflows/affected-by-form/1", {}, "workflows", "affected_by_form",
                 "CHECKS_PER_MINUTE"),
    "simulation": ("simulation", "POST", "/workflows/1/simulate", {"json": {}}, "workflows", "simulate_workflow",
                   "SIMULATIONS_PER_MINUTE"),
}
EVERY = ("data_tables:read", "audit:read", "forms:read", "employees:create", "units:create", "customers:create",
         "workflows:read", "workflows:publish", "workflows:update")


# --- A: a few at a time ------------------------------------------------------------------


@pytest.fixture
def heavy(client, monkeypatch):
    """Sends one of HEAVY, whose work only notes what runs meanwhile."""
    import importlib

    seen = []

    def work(*args, **kwargs):
        seen.append(dict(at_once._running))
        raise AppError(404, "forms.not_found")

    def send(name):
        _, method, path, body, module, function, _ = HEAVY[name]
        monkeypatch.setattr(importlib.import_module(f"modules.{module}.controller"), function, work)
        answer = client.request(method, path, headers=employee_token(permissions=EVERY, organisation_id=ORG), **body)
        return answer.status_code, answer.json()["error"]

    return SimpleNamespace(send=send, seen=seen)


@pytest.mark.parametrize("name", HEAVY)
def test_heavy_work_takes_a_turn_and_gives_it_back(heavy, name):
    assert heavy.send(name) == (404, "forms.not_found")
    assert heavy.seen == [{(ORG, HEAVY[name][0]): 1}] and at_once._running == {}


@pytest.mark.parametrize("name", HEAVY)
def test_it_is_refused_at_once_when_they_are_taken(heavy, monkeypatch, name):
    kind = HEAVY[name][0]
    monkeypatch.setattr(at_once, "_running", {(ORG, kind): at_once.LIMITS[kind][0]})
    asked = []
    with monkeypatch.context() as m:
        m.setattr(at_once, "enforce", lambda *a: asked.append(a))
        assert heavy.send(name) == (503, "common.busy") and heavy.seen == asked == []  # not even Redis
    monkeypatch.setattr(at_once, "_running", {(99, kind): 1})  # another organisation's leaves room
    assert heavy.send(name)[0] == 404


@pytest.mark.parametrize("name", HEAVY)
def test_it_has_a_limit_a_minute(heavy, monkeypatch, name):
    import importlib

    *_, module, _, limit = HEAVY[name]
    monkeypatch.setattr(importlib.import_module(f"modules.{module}.route"), limit, 1)
    assert heavy.send(name)[0] == 404 and heavy.send(name) == (429, "rate_limited")


def test_all_kinds_together_leave_connections_for_the_others():
    assert at_once.IN_ALL < database.engine.pool.size() + database.engine.pool._max_overflow
    assert at_once.PER_ORGANISATION < at_once.IN_ALL
    kinds = ("export", "check", "check", "simulation")
    with at_once.turn(1, kinds[0]), at_once.turn(1, kinds[1]), at_once.turn(1, kinds[2]):
        with pytest.raises(AppError), at_once.turn(1, kinds[3]):
            pass
        with at_once.turn(2, "simulation"), at_once.turn(2, "check"), at_once.turn(3, "check"):
            with pytest.raises(AppError), at_once.turn(4, "import"):
                pass
    assert at_once._running == {}


@pytest.mark.parametrize("path, body", [
    ("query", {"form_id": 1, "measures": ["count"]}), ("summary", {"form_id": 1}), ("overview", {"form_id": 1}),
])
def test_questions_about_results_have_a_limit_too(client, monkeypatch, path, body):
    from modules.results import controller, route

    def work(*args, **kwargs):
        raise AppError(404, "forms.not_found")

    for name in ("query_results", "summary", "overview"):
        monkeypatch.setattr(controller, name, work)
    monkeypatch.setattr(route, "QUERIES_PER_MINUTE", 1)
    sent = [client.post(f"/results/{path}", json=body, headers=employee_token(permissions=["forms:read"])) for _ in "ab"]
    assert [s.status_code for s in sent] == [404, 429], sent[0].text


def test_a_table_export_builds_the_file_without_a_connection(db, monkeypatch):
    table = SimpleNamespace(id=1, organisation_id=ORG, name="T", definition={"columns": [{"key": "a"}, {"key": "b"}]})
    batches = [[(4, {"a": 1}), (7, {"b": "x"})], [(9, {})], []]
    asked, built, logged = [], [], []
    monkeypatch.setattr(spreadsheets.service, "_get", lambda *a: table)
    monkeypatch.setattr(spreadsheets.repository, "count_rows", lambda *a: 3)
    monkeypatch.setattr(spreadsheets.repository, "rows_after", lambda *a, after, limit: asked.append(after) or batches.pop(0))
    line_ = spreadsheets._line
    monkeypatch.setattr(spreadsheets, "_line", lambda sheet, cells, **more: (
        built.append((db.rollbacks, list(cells))), line_(sheet, built[-1][1], **more)))
    monkeypatch.setattr(spreadsheets.audit, "record", lambda *a, data, **k: logged.append(data))
    assert spreadsheets.export(db, 1, SimpleNamespace(organisation_id=ORG), "en")[:2] == b"PK"
    assert asked == [0, 7, 9]
    assert built == [(1, ["id", "a", "b"]), (1, [4, 1, None]), (1, [7, None, "x"]), (1, [9, None, None])]
    assert logged == [{"title": "T", "rows": 3}]


# --- A2: the simulator's time ---------------------------------------------------------------


def test_a_rule_stops_when_its_time_is_over():
    wide = {"and": [{"==": [1, 1]}] * 200}
    with pytest.raises(rules.RuleTimeout), rules.time_limit(-1):
        rules.evaluate(wide)
    assert rules.evaluate(wide) is True  # a saved response's are never cut short
    # one operation that goes through two long lists
    many = {"a": [str(i) for i in range(20_000)], "b": [f"x{i}" for i in range(20_000)]}
    began = time.monotonic()
    with pytest.raises(rules.RuleTimeout), rules.time_limit(0.1):
        rules.evaluate({"any_of": [{"var": "a"}, {"var": "b"}]}, many)
    assert time.monotonic() - began < 2


def test_a_simulation_ends_in_time(desktop, monkeypatch):  # noqa: F811
    big = {"==": [{"+": [1] * 900}, 1]}
    loop = document(
        node("c", "condition", branches=[{"id": f"b{i}", "when": big} for i in range(20)]), node("e", "end"),
        links=[("t", "next", "c"), ("c", "default", "c")],
    )
    monkeypatch.setattr(simulator, "MAX_SECONDS", 0.2)
    began = time.monotonic()
    read = simulated(desktop, loop)
    assert (read["stopped"]["code"], read["outcome"]) == ("simulate_too_slow", None)
    assert read["steps"][-1]["status"] == "stopped" and time.monotonic() - began < 3


# --- A4, A5: workflows that start others ---------------------------------------------------------


def starting(id, times):
    return line(*(child(id, f"n{i}") for i in range(times)), trigger={"events": [], "form_id": None})


def test_what_one_response_starts_is_multiplied(live):  # noqa: F811
    live.update({5: starting(6, 15), 6: starting(7, 13), 7: started_by_another()})  # 1 + 15 * (1 + 13)
    assert found(line(child(5))) == [("workflow_too_many", "sub", None, "config.workflow_id")]
    live[5] = starting(6, 2)  # 29
    assert found(line(child(5))) == []
    # many that each start few
    assert found(line(*(child(5, f"s{i}") for i in range(7)))) == [("workflow_too_many", "s0", None, "config.workflow_id")]


def test_each_workflow_below_is_worked_out_once(live, monkeypatch):  # noqa: F811
    live.update({i: calling(50, 51) for i in range(1, 31)} | {50: started_by_another(), 51: started_by_another()})
    asked, requester = [], checks._requester
    monkeypatch.setattr(checks, "_requester", lambda d, form: asked.append(d) or requester(d, form))
    assert found(line(*(child(i, f"s{i}") for i in range(1, 31)))) == []
    assert len(asked) == 1 + 32  # the document itself, and each of those below it


def test_workflows_that_start_the_same_ones_are_checked_for_a_form_together(live, monkeypatch):  # noqa: F811
    from modules.forms import repository as forms_repo
    from modules.workflows import service
    from modules.workflows.document import WorkflowDocument

    live.update({50: calling(51), 51: started_by_another()} | {i: line(child(50)) for i in range(1, 11)})
    versions = [(SimpleNamespace(id=i, name=f"W{i}", organisation_id=ORG), SimpleNamespace(document=d)) for i, d in live.items()]
    monkeypatch.setattr(checks.repository, "live_versions", lambda db, organisation_id: versions)
    monkeypatch.setattr(forms_repo, "names_in_organisation", lambda db, ids, organisation_id: {i: "F" for i in ids})
    monkeypatch.setattr(service.dashboards_service, "broken_by_form", lambda *a: [])
    read, asked, requester = [], [], checks._requester
    parse = WorkflowDocument.model_validate
    monkeypatch.setattr(WorkflowDocument, "model_validate", lambda d: read.append(1) or parse(d))
    monkeypatch.setattr(checks, "_requester", lambda d, form: asked.append(1) or requester(d, form))
    form_id = live[1]["nodes"][0]["config"]["form_id"]
    who = SimpleNamespace(id=1, organisation_id=ORG, is_admin=True, permissions=[])
    assert service.affected_by_form(None, form_id, who, "en").workflows == []
    assert (len(read), len(asked)) == (12, 10 + 2)  # each once, and not again for each that starts it


def test_no_more_are_read_than_may_start(live, monkeypatch):  # noqa: F811
    live.update({i: calling(*(1000 * i + j for j in range(150))) for i in range(1, 4)})
    wanted, read = [], checks.repository.live_documents
    monkeypatch.setattr(checks.repository, "live_documents", lambda db, ids, o: wanted.append(len(ids)) or read(db, ids, o))
    assert ("workflow_too_many", "s1", None, "config.workflow_id") in found(line(*(child(i, f"s{i}") for i in (1, 2, 3))))
    assert wanted == [3] and MAX_STARTED < 450


def test_a_family_that_has_grown_too_large_stops(runs, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sub_workflows, "MAX_FAMILY", 2)
    runs.publish(document(node("done", "end"), links=[("t", "next", "done")], **BELOW), id=2)
    runs.publish(document(
        *(node(f"s{i}", "sub_workflow", workflow_id=2) for i in range(4)), node("e", "end"),
        links=[("t", "next", "s0"), *((f"s{i}", "next", f"s{i + 1}") for i in range(3)), ("s3", "next", "e")],
    ))
    runs.event()
    for _ in range(12):
        runs.run()
    top, *below = runs.instances
    assert (top.status, top.error, top.current_node_id, len(below)) == ("failed", "too_many_started", "s2", 2)
    assert ok(ask(runs, "GET", f"/{top.id}"))["can_retry"] is False


# --- B1, B2: the order tells no time ----------------------------------------------------------------


AT = ("08:00:00", "09:15:07", "10:30:00")


@pytest.fixture
def dated(log):  # noqa: F811
    """Three entries of 22 December, the middle one of a run that knew who sent a
    response that is anonymous now, and one of the day before."""
    log.publish(straight())
    log.event()
    sql(log, "DELETE FROM audit_events")
    day = log.now.replace(hour=0, minute=0) - timedelta(days=2)
    times = [day + timedelta(hours=int(t[:2]), minutes=int(t[3:5]), seconds=int(t[6:])) for t in AT]
    plain = dict(organisation_id=ORG, severity=2, entity_type="unit", entity_id=1, actor_id=9)
    log.add([
        AuditEvent(id=70, action="unit.updated", occurred_at=day - timedelta(hours=1), **plain),
        AuditEvent(id=71, action="unit.updated", occurred_at=times[0], **plain),
        AuditEvent(id=72, action="workflow.step", occurred_at=times[1], organisation_id=ORG, severity=2,
                   entity_type="workflow_instance", entity_id=1, data={"submission_id": 500, "workflow_id": 1, "step": 1}),
        AuditEvent(id=73, action="unit.updated", occurred_at=times[2], **plain),
    ])
    log.day = day
    return log


def page(world, query="", who=8):
    answer = world.client.get(f"/audit/events{query}", headers=employee_token(
        id=who, organisation_id=ORG, permissions=["audit:read"], is_admin=True))
    return answer


def test_an_entry_that_says_only_its_day_has_no_place_in_it(dated):
    assert [e["id"] for e in events(dated)] == [73, 72, 71, 70]
    make_anonymous(dated)
    shown = events(dated)
    assert [e["action"] for e in shown] == ["unit.updated", "unit.updated", "workflow.step", "unit.updated"]
    hidden = shown[2]
    assert hidden["id"] < 0 and hidden["occurred_at"].startswith(f"{dated.day:%Y-%m-%d}T00:00:00")
    assert "72" not in (str(hidden["id"]), str(hidden["correlation_id"])) and events(dated)[2]["id"] == hidden["id"]
    assert [e["id"] for e in history(dated)] == [hidden["id"]]


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_paging_misses_and_repeats_nothing_and_its_cursor_says_nothing(dated, limit):
    import base64

    make_anonymous(dated)
    every, got, cursor = [e["id"] for e in events(dated)], [], ""
    while cursor is not None:
        read = page(dated, f"?limit={limit}" + (f"&cursor={cursor}" if cursor else "")).json()
        got += [e["id"] for e in read["items"]]
        cursor = read["next_cursor"]
        if cursor and read["items"][-1]["id"] < 0:
            token = cursor.lstrip("~")
            assert len(cursor) <= 120 and b"72" != base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    assert got == every


def test_a_guessed_cursor_of_it_is_no_cursor(dated):
    make_anonymous(dated)
    guessed = audit_repo.encode_cursor(SimpleNamespace(id=72))
    unknown = audit_repo.encode_cursor(SimpleNamespace(id=999))
    for cursor in (guessed, unknown):
        assert (page(dated, f"?cursor={cursor}").status_code, page(dated, f"?cursor={cursor}").json()["error"]) == (
            422, "audit.invalid_cursor")


def test_bounds_and_a_request_s_id_do_not_give_its_time(dated):
    make_anonymous(dated)
    day = f"{dated.day:%Y-%m-%d}"

    def has(query):
        return any(e["id"] < 0 for e in page(dated, query).json()["items"])

    assert has(f"?occurred_from={day}T00:00:00Z") and not has(f"?occurred_from={day}T00:00:01Z")
    assert has(f"?occurred_to={day}T00:00:01Z") and not has(f"?occurred_to={day}T00:00:00Z")
    sql(dated, "UPDATE audit_events SET correlation_id = '00000000000000000000000000000005'")
    found_ = page(dated, "?correlation_id=00000000-0000-0000-0000-000000000005").json()["items"]
    assert [e["id"] for e in found_] == [73, 71, 70]


def test_the_runs_are_in_the_order_that_is_told(runs):  # noqa: F811
    runs.publish(straight())
    for id in (501, 502, 503):
        runs.respond(id)
        sql(runs, f"DELETE FROM submissions WHERE id = {id}")
        sql(runs, f"INSERT INTO submissions (id, form_id, organisation_id, user_id) VALUES ({id}, 7, 10, 2)")
        runs.event(submission=id, id=id)
    day = runs.now.replace(hour=0)
    for id, hours in ((1, 9), (2, 10), (3, 11)):
        runs.change(id, updated_at=day + timedelta(hours=hours))
    sql(runs, "INSERT INTO forms (id, name, type, settings) VALUES (8, 'Anon', 'questionnaire', '{\"anonymous\": true}')")
    assert [r["id"] for r in ok(ask(runs, "GET"))["items"]] == [3, 2, 1]
    sql(runs, "UPDATE submissions SET form_id = 8 WHERE id = 502")
    assert [r["id"] for r in ok(ask(runs, "GET"))["items"]] == [3, 1, 2]
    sql(runs, "UPDATE workflow_instances SET status = 'failed', error = 'rule_failed'")
    assert [r["id"] for r in ok(ask(runs, "GET", "/stuck"))["items"]] == [3, 1, 2]


@pytest.fixture(params=[False, True], ids=["open", "done"])
def three(log, request):  # noqa: F811
    """Three tasks of employee 3 on one day, and the order employee 8 reads
    them in. The second is of a form step whose form isn't anonymous."""
    log.publish(asks(approval(someone(3))))
    for id in (500, 501, 502):
        log.respond(id)
        log.event(submission=id, id=id)
        log.run()
    sql(log, "INSERT INTO submissions (id, form_id, organisation_id, user_id) VALUES (502, 7, 10, 2)")
    sql(log, "INSERT INTO forms (id, name, type, settings, organisation_id) VALUES (70, 'Step', 'questionnaire', '{}', 10)")
    sql(log, "UPDATE workflow_versions SET document = json_set(document, '$.nodes[1].config.form_id', 70)")
    day, column = log.now.replace(hour=0), "decided_at" if request.param else "opened_at"
    sql(log, f"UPDATE workflow_tasks SET status = '{'done' if request.param else 'open'}'")
    sql(log, "UPDATE workflow_tasks SET kind = 'form' WHERE id = 2")
    for id, hours in ((1, 9), (2, 10), (3, 11)):
        sql(log, f"UPDATE workflow_tasks SET {column} = '{day:%Y-%m-%d} {hours:02}:00:00.000000' WHERE id = {id}")

    def listed(who=8):
        items = call(log, who, "GET", "?scope=all" + "&status=done" * request.param, None, READ).json()["items"]
        told = [t[column] for t in items if t[column]]
        assert told == sorted(told, reverse=request.param)  # as it is shown
        return [t["id"] for t in items]

    return SimpleNamespace(
        world=log, listed=listed, done=request.param, by_time=[3, 2, 1] if request.param else [1, 2, 3],
        last=[3, 1, 2] if request.param else [1, 3, 2], by_day=[3, 1, 2] if request.param else [2, 1, 3],
    )


def test_nor_do_everyone_s_tasks_tell_a_time_by_their_order(three):
    assert three.listed() == three.by_time  # its time is told
    sql(three.world, "UPDATE forms SET settings = '{\"anonymous\": true}' WHERE id = 70")
    assert three.listed() == three.last  # it isn't: last, whatever it was
    assert three.listed(3) == three.by_time  # but to whose it is


@pytest.mark.parametrize("case", ["the sender is known", "the sender's own, who is gone", "by a delegation that is over"])
def test_nor_does_the_order_of_one_on_an_anonymous_response(three, case):
    sql(three.world, "INSERT INTO forms (id, name, type, settings, organisation_id) "
                     "VALUES (8, 'Anon', 'questionnaire', '{\"anonymous\": true}', 10)")
    sql(three.world, "UPDATE submissions SET form_id = 8 WHERE id = 501")
    expected = three.last
    if case == "the sender's own, who is gone":
        sql(three.world, "UPDATE workflow_instances SET requester_id = NULL WHERE id = 2")
        sql(three.world, "UPDATE workflow_tasks SET trace = '{\"kind\": \"requester\"}' WHERE id = 2")
    elif case == "by a delegation that is over":
        # the reader's until it ended. What they have done stays theirs
        sql(three.world, "UPDATE workflow_tasks SET kind = 'approval', assignee_id = 8, delegated_from_id = 3 WHERE id = 2")
        expected = three.by_time if three.done else three.by_day
    assert three.listed() == expected


# --- B3: who has a post --------------------------------------------------------------------------------


@pytest.mark.parametrize("rule", [
    {"kind": "role", "role_id": HR, "unit_id": 40}, {"kind": "unit_head", "unit_id": 40},
    {"kind": "manager", "of": "subject"}, {"kind": "manager"},
])
@pytest.mark.parametrize("mode", ["any", "all"])
def test_trying_requesters_does_not_tell_who_has_a_post(desktop, rule, mode):  # noqa: F811
    few = tuple(p for p in ALL if p != "employees:read")
    desktop.people[3].role_id = HR  # alone with it in 40, its head, and the manager of 2
    desktop.people[2].role_id = desktop.people[4].role_id = 5
    desktop.people[6].unit_id = desktop.people[7].unit_id = 50
    read = [
        seen(desktop, asks(approval(rule, mode=mode)), *few, units=(40, 50), requester_id=who, subject_id=2)
        for who in (2, 3, 4)
    ]
    assert read[0] == read[1] == read[2]
    assert read[0]["outcome"] == "approved" and step(read[0], "ask")["hidden_people"] == 1
    # who may see posts is told as before
    told = seen(desktop, asks(approval(rule, mode=mode)), *ALL, units=(40, 50), requester_id=3, subject_id=2)
    assert rule == {"kind": "manager"} or told["stopped"]["code"] == "no_approver"


def test_nor_does_naming_somebody_next_to_a_role(desktop):  # noqa: F811
    few = tuple(p for p in ALL if p != "employees:read")
    with_role, without = (
        step(seen(desktop, asks(approval(someone(who), {"kind": "role", "role_id": HR, "unit_id": 40}, mode="all")),
                  *few, units=(40, 50)), "ask")["hidden_people"] for who in (6, 3)
    )
    assert with_role == without


# --- B4, B5: a row that others have written in ------------------------------------------------------------


UPSERT = straight(act("w", "upsert", LEAVES, **match("who", q("why")), values={"days": q("days")}))


def answers(world, id, why, days="5"):
    world.submissions[id].answers = {"1": days, "2": why}


def again(world, node_id="w"):
    world.change(1, status="running", current_node_id=node_id, available_at=world.now)
    world.run()


@pytest.mark.parametrize("other", ["response", "person", None])
def test_an_upsert_leaves_a_row_that_is_somebody_else_s_too(grid, other):  # noqa: F811
    answers(grid, 500, "x")
    start(grid, UPSERT)
    if other == "response":
        another(grid, 501, "9")
        answers(grid, 501, "x")
        grid.publish(straight(act("w", "upsert", LEAVES, **match("who", q("why")), values={"cover": "note"})), id=2)
        start(grid, submission=501)
    elif other == "person":
        with database.SystemSession() as db:
            db.get(DataTableRow, 1).data = {"who": "x", "days": 5, "cover": "note"}
            db.commit()
    answers(grid, 500, "y", "7")
    again(grid)
    if other is None:
        assert held(grid) == [{"who": "y", "days": 7}]
        return
    assert held(grid) == [{"who": "x", "days": 5, "cover": "note"}, {"who": "y", "days": 7}]
    mine = [(r.row_id, r.created, r.is_current) for r in grid.rows(WorkflowTableRow) if r.instance_id == 1]
    assert mine == [(1, False, False), (2, True, True)]
    # and from then on it is the new one that it changes
    answers(grid, 500, "z", "8")
    again(grid)
    assert held(grid)[1:] == [{"who": "z", "days": 8}]


def one_more(grid, id, number=None, **values):  # noqa: F811
    """A run about response `id` finds the row by its answer and writes `values`."""
    steps = [act("f", "find", LEAVES, **match("who", q("why"))), act("w", "update", LEAVES, **match("who", q("why")), values=values)]
    grid.publish(straight(*steps), **({"id": number} if number else {"number": 2}))


COUNT = {"days": {"+": [{"var": "rows.f.days"}, 1]}}


@pytest.mark.parametrize("wrote", ["over", "one more", "nothing"])
def test_an_upsert_leaves_a_row_that_another_response_s_run_has(grid, wrote):  # noqa: F811
    """Also when all it holds is its own again."""
    answers(grid, 500, "x")
    start(grid, UPSERT)
    another(grid, 501, "9")
    answers(grid, 501, "x", "9")
    if wrote == "nothing":
        grid.publish(straight(act("f", "find", LEAVES, **match("who", q("why")))), id=2)
    else:
        one_more(grid, 501, 2, **(COUNT if wrote == "one more" else {"days": q("days")}))
    start(grid, submission=501)
    answers(grid, 500, "x", "6")
    again(grid)
    answers(grid, 500, "y", "7")
    again(grid)
    assert held(grid) == [{"who": "x", "days": 6}, {"who": "y", "days": 7}]


def test_erasing_who_made_a_row_leaves_one_that_another_counted_in(grid):  # noqa: F811
    answers(grid, 500, "x")
    start(grid, straight(insert(who=q("why"), days=q("days"))))
    another(grid, 501, "9")
    answers(grid, 501, "x", "9")
    one_more(grid, 501, **COUNT)
    start(grid, submission=501)
    assert held(grid) == [{"who": "x", "days": 6}]
    erase(grid, 500)
    assert held(grid) == [{}]  # the count was made of its answer


@pytest.mark.parametrize("other", ["response", "person"])
def test_erasing_who_made_a_row_leaves_what_others_wrote_in_it(grid, other):  # noqa: F811
    answers(grid, 500, "x")
    start(grid, straight(insert(who=q("why"), days=q("days"))))
    if other == "response":
        another(grid, 501, "9")
        answers(grid, 501, "x", "9")
        grid.publish(straight(act("w", "update", LEAVES, **match("who", q("why")), values={"days": q("days")})), number=2)
        start(grid, submission=501)
    else:
        from modules.data_tables import repository as rows_repo

        with database.organisation_session(ORG) as db:
            db.get(DataTableRow, 1).data = {"who": "x", "days": 9}
            rows_repo.forget_sources(db, ORG, [1], ["days"])
            db.commit()
    erase(grid, 500)
    assert held(grid) == [{"days": 9}]
    assert sources(grid) == ([("", 501), ("days", 501)] if other == "response" else [])
    if other == "response":  # and then nothing is left of either
        erase(grid, 501)
        assert held(grid) == [{}]


def test_a_row_nobody_else_wrote_in_still_goes(grid):  # noqa: F811
    start(grid, straight(insert()))
    erase(grid, 500)
    assert held(grid) == []


# --- B7 ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("limit", ["CREATES_PER_MINUTE", "CREATES_PER_HOUR"])
def test_delegations_are_made_a_few_at_a_time(client, monkeypatch, limit):
    from modules.delegations import controller, route

    def work(*args, **kwargs):
        raise AppError(404, "delegations.not_found")

    monkeypatch.setattr(controller, "create", work)
    monkeypatch.setattr(route, limit, 1)
    body = {"delegate_id": 6, "ends_at": "2030-01-01T00:00:00Z"}
    sent = [client.post("/delegations", json=body, headers=employee_token(id=id)) for id in (2, 2, 3)]
    assert [s.status_code for s in sent] == [404, 429, 404]


# --- B8 ---------------------------------------------------------------------------------------------------


def test_a_trigger_nobody_uses_may_hold_nothing(live):  # noqa: F811
    unused = {"events": [], "form_id": None, "filter": {"==": [1, 2]}, "fields": {"total": {"+": [3, 4]}}}
    assert found(line(trigger=unused)) == [
        ("filter_in_sub", "start", None, "config.filter"), ("fields_in_sub", "start", None, "config.fields"),
    ]
    assert found(line(trigger={"events": [], "form_id": None, "filter": None, "fields": {}})) == []


# --- B9: the nightly check ----------------------------------------------------------------------------------


def test_new_runs_and_one_organisation_do_not_keep_the_others_from_the_check(runs):  # noqa: F811
    then = runs.now - timedelta(days=3)
    common = dict(workflow_id=1, version_id=1, current_node_id="e", status="completed", chain_seq=1)
    runs.add([
        *(WorkflowInstance(id=i, organisation_id=ORG, chain_checked_at=None, **common) for i in range(1, 9)),
        *(WorkflowInstance(id=20 + i, organisation_id=ORG, chain_checked_at=then + timedelta(hours=i), **common)
          for i in range(3)),
        WorkflowInstance(id=40, organisation_id=20, chain_checked_at=None, **common),
        WorkflowInstance(id=41, organisation_id=20, chain_checked_at=runs.now, **common),  # tonight already
        WorkflowInstance(id=42, organisation_id=20, chain_checked_at=then, **{**common, "chain_seq": None}),
    ])
    with database.SystemSession() as db:
        assert audit_repo.unchecked_runs(db, before=runs.now, limit=5) == [20, 1, 40, 21, 2]
        every = audit_repo.unchecked_runs(db, before=runs.now, limit=99)
        assert sorted(every) == [*range(1, 9), 20, 21, 22, 40]


def test_the_check_takes_them_in_batches(db, monkeypatch):
    asked = []
    monkeypatch.setattr(audit_repo, "chained_since", lambda db: None)
    monkeypatch.setattr(audit_repo, "unchecked_runs", lambda db, *, before, limit: list(range(1, 6)))
    monkeypatch.setattr(audit_repo, "lock_unchecked_runs", lambda db, ids, *, before: asked.append(ids) or [])
    monkeypatch.setattr(chain.AuditEnv, "AUDIT_VERIFY_BATCH_SIZE", 2)
    assert chain.verify(db) == {"checked": 0, "found": 0} and asked == [[1, 2], [3, 4], [5]]


# --- B10 ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path, flagged", [
    ("submission.status", True), ("submission.attempt_number", True), ("hidden.region", True),
    ("submission.score", False), ("q.days", False), ("requester.id", False),
])
def test_what_a_simulation_takes_for_granted_is_said(desktop, path, flagged):  # noqa: F811
    read = simulated(desktop, branching(b={"==": [{"var": path}, "late"]}))
    assert ("response_assumed" in step(read, "c")["flags"]) == flagged
    assert read["steps"][0]["flags"] == []


@pytest.mark.parametrize("read, flagged", [("hidden.src", True), ("q.days", False)])
def test_so_is_what_the_form_s_own_rules_read(desktop, monkeypatch, read, flagged):  # noqa: F811
    form = SimpleNamespace(
        id=7, organisation_id=ORG, type="questionnaire", settings={}, sections=[],
        fields=[SimpleNamespace(id=1, key="days", visible_if=None, config=None, is_required=False, type="text"),
                SimpleNamespace(id=2, key="why", visible_if={"==": [{"var": read}, "vip"]}, config=None, is_required=False, type="text")],
    )
    monkeypatch.setattr(simulator._Walk, "_form", lambda self, form_id: form)
    monkeypatch.setattr(simulator._Walk, "_try", lambda self, form, view: {})
    monkeypatch.setattr(simulator.forms_service, "published", lambda f: f)
    monkeypatch.setattr(simulator.form_access, "can_see_answers", lambda employee, f: True)
    assert ("response_assumed" in simulated(desktop, straight())["steps"][0]["flags"]) == flagged


# --- on Postgres ----------------------------------------------------------------------------------------------


def test_each_query_names_the_organisation():
    asked = []

    class Recorder:
        def scalar(self, stmt):
            asked.append(stmt)

        def scalars(self, stmt):
            asked.append(stmt)
            return []

        execute = scalars

    from modules.data_tables import repository as rows_repo
    from modules.workflows import repository, table_repository

    repository.family_size(Recorder(), SimpleNamespace(id=5, organisation_id=ORG))
    table_repository.is_only_its(Recorder(), SimpleNamespace(id=5, organisation_id=ORG, updated_by=None, data={}), 1)
    table_repository.written_by_others(Recorder(), [5], [6], ORG)
    rows_repo.filled_columns(Recorder(), 1, ORG, [5])
    for stmt in asked:
        text = str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
        assert f"organisation_id = {ORG}" in text
