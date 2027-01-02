"""Workflows, data tables and data from outside as sources of charts (E4.6)."""

import io
import json
import socket
import threading
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from types import SimpleNamespace

import psycopg2
import pytest
from openpyxl import Workbook
from sqlalchemy.dialects import mysql, postgresql

from common.errors import AppError
from common.services import safe_http
from modules.auth.dto import EmployeePrincipal
from modules.dashboards import others, rows
from modules.dashboards import service as dashboards
from modules.dashboards.model import Dashboard
from modules.data_tables import repository as tables_repository
from modules.datasets import external, reader
from modules.datasets import repository as datasets_repository
from modules.datasets import service as datasets
from modules.datasets.model import Dataset
from modules.schemas.dto import Query
from modules.workflows import repository as workflows_repository

PG, MY = postgresql.dialect(), mysql.dialect()
MINE = 10


def person(*permissions, role_id=3, admin=False, units=(4,)):
    return EmployeePrincipal.model_construct(
        id=1, organisation_id=MINE, role_id=role_id, permissions=list(permissions), is_admin=admin,
        is_platform_admin=False, unit_id=units[0], assigned_unit_ids=list(units),
    )


def query(source, **more):
    return Query.model_validate({
        "source": source, "measures": [{"name": "n", "agg": "count"}], **more,
    })


def sql(statement, dialect=PG):
    return " ".join(str(statement.compile(dialect=dialect)).split())


def dataset(kind="file", **more):
    return Dataset(**{
        "id": 5, "organisation_id": MINE, "name": "Sales", "kind": kind, "role_ids": [3], "drift": [], "config": {},
        "columns": [{"key": "city", "name": "City", "type": "text"}, {"key": "total", "name": "Total", "type": "number"},
                    {"key": "day", "name": "Day", "type": "date"}], **more,
    })


# --- reading files -----------------------------------------------------------------


def test_a_csv_s_types_are_the_narrowest_that_fit():
    parsed = reader.read_file("a.csv", "City;Total;Phone;Day;Paid;المدينة\nCairo;1.5;0501;2026-01-02;yes;جدة\n;2;0502;;no;\n".encode())
    types = {c["name"]: c["type"] for c in parsed.columns}
    assert types == {"City": "text", "Total": "number", "Phone": "text", "Day": "date", "Paid": "boolean", "المدينة": "text"}
    keys = {c["name"]: c["key"] for c in parsed.columns}
    assert parsed.rows[0][keys["Total"]] == 1.5 and parsed.rows[0][keys["Phone"]] == "0501"
    assert keys["City"] not in parsed.rows[1]  # no value, no key
    # a query can name every one of them
    for key in keys.values():
        query({"type": "dataset", "dataset_id": 1}, dimensions=[{"field": f"columns.{key}"}])


def test_a_column_s_key_doesn_t_depend_on_the_others():
    assert reader.key_of("City") == reader.key_of("City") != reader.key_of("city")
    assert len({reader.key_of(n) for n in ("A b", "a_b", "a b", "A-b")}) == 4


def test_a_workbook_is_read_through_the_imports_reader():
    book = Workbook()
    book.active.append(["City", "Total", "When"])
    book.active.append(["Cairo", 3, datetime(2026, 1, 2)])
    data = io.BytesIO()
    book.save(data)
    parsed = reader.read_file("a.XLSX", data.getvalue())
    assert [c["type"] for c in parsed.columns] == ["text", "number", "date"]
    assert list(parsed.rows[0].values()) == ["Cairo", 3, "2026-01-02"]


def test_json_is_flattened():
    parsed = reader.read_json({"total": 1, "items": [
        {"a": {"b": {"c": 1}}, "tags": ["x", "y"], "at": "2026-01-02T23:00:00-03:00", "lines": [{"no": 1}]}, {"a": None},
    ]})
    assert {c["name"]: c["type"] for c in parsed.columns} == {
        "a.b.c": "number", "tags": "text", "at": "datetime", "a": "text"}
    assert parsed.rows[0][reader.key_of("at")] == "2026-01-03T02:00:00+00:00"
    assert reader.read_json({"x": {"y": [{"z": 1}]}}, "x.y").rows == [{"z": 1}]


@pytest.mark.parametrize("name, data, code", [
    ("a.txt", b"a", "file_type"), ("a.xlsx", b"no", "unreadable_file"), ("a.json", b"{", "unreadable_file"),
    ("a.json", b"[" * 100_000, "unreadable_file"), ("a.json", b'{"a": 1}', "no_records"), ("a.csv", b"a,b\n", "empty"),
    ("a.csv", b"a,a\n1,2\n", "duplicate_column"), ("a.json", b"[]", "empty"),
], ids=range(8))
def test_what_can_t_be_read_says_why(name, data, code):
    with pytest.raises(AppError) as said:
        reader.read_file(name, data)
    assert said.value.code == f"datasets.{code}"


def test_a_row_limit(monkeypatch):
    monkeypatch.setattr(reader.Env, "DATASETS_MAX_ROWS", 1)
    with pytest.raises(AppError):
        reader.read_file("a.csv", b"a\n1\n2\n")


# --- an outside database -----------------------------------------------------------


@pytest.mark.parametrize("grants, allowed", [
    (["GRANT USAGE ON *.* TO `r`@`%`", "GRANT SELECT, SHOW VIEW ON `shop`.* TO `r`@`%`"], True),
    (["GRANT SELECT (`a`, `b`) ON `shop`.`t` TO `r`@`%`"], True),
    (["GRANT SELECT, INSERT ON `shop`.* TO `r`@`%`"], False), (["GRANT ALL PRIVILEGES ON *.* TO `r`@`%`"], False),
    (["GRANT SELECT ON *.* TO `r`@`%` WITH GRANT OPTION"], False), (["GRANT `writer`@`%` TO `r`@`%`"], False), ([], False),
])
def test_only_a_user_that_only_reads(grants, allowed):
    assert external.reads_only(grants) is allowed


def test_a_private_address_is_never_connected_to(monkeypatch):
    monkeypatch.setattr(safe_http.Env, "CONNECTORS_ALLOW_PRIVATE_URLS", False)
    monkeypatch.setattr(psycopg2, "connect", lambda **kw: pytest.fail("connected"))
    for host in ("127.0.0.1", "10.0.0.5", "169.254.169.254", "localhost"):
        target = external.Target("postgres", host, 5432, "d", "u", "pw-secret", "t")
        with pytest.raises(external.Failure) as said:
            with external.connect(target, seconds=1):
                pass
        assert said.value.code == "unsafe" and "pw-secret" not in repr(target)


def test_the_checked_address_is_the_one_connected_to_with_tls(monkeypatch):
    asked = {}

    def connect(**kw):
        asked.update(kw)
        raise psycopg2.OperationalError("password=pw-secret")

    monkeypatch.setattr(safe_http.Env, "CONNECTORS_ALLOW_PRIVATE_URLS", False)
    monkeypatch.setattr(safe_http, "resolve", lambda host, port: ["93.184.216.34"])
    monkeypatch.setattr(psycopg2, "connect", connect)
    monkeypatch.setattr(external, "_Relay", lambda address, port, seconds: asked.update(to=(address, port)) or (
        SimpleNamespace(port=9, ended=None, stop=lambda: None)))
    with pytest.raises(external.Failure) as said:
        with external.connect(external.Target("postgres", "db.example.com", 5432, "d", "u", "p", "t"), seconds=1):
            pass
    # through the relay, with the certificate still asked for in the host's name
    assert asked["to"] == ("93.184.216.34", 5432) and (asked["hostaddr"], asked["port"]) == ("127.0.0.1", 9)
    assert (asked["host"], asked["sslmode"], str(said.value)) == ("db.example.com", "verify-full", "unreachable")


def test_an_outside_table_s_names_are_quoted_and_mysql_gets_its_own_words():
    bad = 'x"`; DROP TABLE t; --'
    row = dataset("mysql", columns=[{"key": "k", "name": bad, "type": "date"}], config={
        "host": "h", "port": 1, "database": "shop", "username": "u", "table": "orders", "verify_tls": True})
    asked = query({"type": "dataset", "dataset_id": 5}, dimensions=[{"field": "columns.k", "bucket": "quarter"}],
                  sort=[{"by": "n", "direction": "desc"}])
    text = sql(rows.compile_rows(asked, others._outside(row, "UTC")), MY)
    assert "`x\"``; DROP TABLE t; --`" in text and "shop.orders" in text and "str_to_date" in text
    assert "NULLS LAST" not in text and "date_trunc" not in text
    row.kind, row.config = "postgres", {**row.config, "table": "s.orders"}
    text = sql(rows.compile_rows(asked, others._outside(row, "UTC")))
    assert '"x""`; DROP TABLE t; --"' in text and "s.orders" in text and "date_trunc" in text


# --- who may chart what ------------------------------------------------------------


@pytest.fixture
def one_dataset(monkeypatch):
    row = dataset()
    monkeypatch.setattr(
        datasets_repository, "get",
        lambda db, id_, org, lock=False: row if (id_, org) == (row.id, row.organisation_id) else None)
    monkeypatch.setattr(datasets_repository, "list_datasets", lambda db, org: [row] if org == row.organisation_id else [])
    return row


@pytest.mark.parametrize("who, sees", [
    (person("datasets:update", role_id=9), True), (person("datasets:read"), True),
    (person("datasets:read", role_id=9), False), (person("dashboards:read", "dashboards:update"), False),
    (person("datasets:read", role_id=None), False),
])
def test_a_dataset_is_for_its_roles(one_dataset, who, sees):
    source = others.source_of("dataset", 5)
    assert bool(datasets.readable(None, who)) is sees
    if sees:
        assert others.open_source(None, who, source).name == "Sales"
    else:
        with pytest.raises(AppError) as said:
            others.open_source(None, who, source)
        assert said.value.status_code == 404


def test_another_organisation_s_dataset_is_a_404(one_dataset):
    one_dataset.organisation_id = 20
    with pytest.raises(AppError) as said:
        others.open_source(None, person("datasets:update"), others.source_of("dataset", 5))
    assert said.value.status_code == 404


def test_stored_rows_are_read_for_one_organisation_and_dataset(one_dataset):
    opened = others.open_source(None, person("datasets:read"), others.source_of("dataset", 5))
    statement = rows.compile_rows(query(
        {"type": "dataset", "dataset_id": 5}, dimensions=[{"field": "columns.city"}],
        filters={">": [{"var": "columns.total"}, 3]}), opened.rows)
    compiled = statement.compile(dialect=PG)
    assert {v for k, v in compiled.params.items() if "organisation" in k} == {MINE}
    assert {v for k, v in compiled.params.items() if "dataset_id" in k} == {5}
    for field in ("columns.nothing", "data", "organisation_id"):
        with pytest.raises(AppError) as said:
            rows.compile_rows(query({"type": "dataset", "dataset_id": 5}, dimensions=[{"field": field}]), opened.rows)
        assert said.value.code == "dashboards.unknown_field"


def test_a_data_table_s_links_aren_t_offered(monkeypatch):
    table = SimpleNamespace(id=4, name="T", organisation_id=MINE, definition={
        "access": {"read": [3], "write": []},
        "columns": [{"key": "a", "label": "A", "type": "text"}, {"key": "l", "type": "link", "table_id": 9}]})
    monkeypatch.setattr(tables_repository, "get_table", lambda db, id_, org: table if org == MINE else None)
    source = others.source_of("table", 4)
    assert list(others.open_source(None, person("data_tables:read"), source).fields) == ["columns.a"]
    with pytest.raises(AppError):
        others.open_source(None, person("data_tables:read", role_id=8), source)


# --- workflows ---------------------------------------------------------------------


@pytest.fixture
def workflow(monkeypatch):
    monkeypatch.setattr(workflows_repository, "get_workflow", lambda db, id_, org: (
        SimpleNamespace(id=id_, name="Leave") if org == MINE else None))


def opened(kind, who):
    return others.open_source(None, who, others.source_of(kind, 2), timezone="Asia/Dubai")


def test_a_workflow_needs_workflows_read(workflow):
    with pytest.raises(AppError) as said:
        opened("workflow", person("dashboards:read", "submissions:read"))
    assert said.value.status_code == 404


def test_only_an_admin_s_runs_are_of_every_unit(workflow):
    asked = query({"type": "workflow", "workflow_id": 2})
    mine = opened("workflow", person("workflows:read", units=(4,)))
    assert mine.units == {4} and mine.scope == "units"
    limit = "ELSE workflow_instances.unit_id END IN"
    assert limit in sql(rows.compile_rows(asked, mine.rows))
    every = opened("workflow", person("workflows:read", admin=True))
    assert every.units is None and limit not in sql(rows.compile_rows(asked, every.rows))


def test_an_anonymous_response_s_tasks_and_times_aren_t_told(workflow):
    admin = person("workflows:read", "employees:read", admin=True)
    tasks = opened("workflow_tasks", admin)
    text = sql(rows.compile_rows(query({"type": "workflow_tasks", "workflow_id": 2}), tasks.rows))
    where = text.split("WHERE", 1)[1]
    assert "respondent_key" in where and "NOT (" in where
    runs = opened("workflow", admin)
    hours = sql(runs.rows.columns["run_hours"])
    assert "respondent_key" in hours and hours.startswith("CASE WHEN (submissions.id IS NOT NULL AND")
    assert "subject_unit_id" in sql(runs.rows.columns["unit"])


def test_people_are_named_only_to_who_may_read_employees(workflow):
    assert "assignee" in opened("workflow_tasks", person("workflows:read", "employees:read")).fields
    assert "assignee" not in opened("workflow_tasks", person("workflows:read")).fields


# --- columns that go ---------------------------------------------------------------


def test_a_column_that_went_or_changed_is_marked_until_it_is_back():
    row = dataset()
    now = [{"key": "city", "name": "City", "type": "number"}, {"key": "day", "name": "Day", "type": "date"}]
    row.drift = datasets._drifted(row, now)
    assert [(d["key"], d["problem"]) for d in row.drift] == [("city", "type"), ("total", "missing")]
    row.columns = now
    row.drift = datasets._drifted(row, now)  # read again: still marked
    assert len(row.drift) == 2
    assert datasets._drifted(row, dataset().columns) == []


def test_what_a_dataset_tells_of_where_it_comes_from():
    row = dataset("url", config={"host": "api.example.com", "records_path": ""}, secret_encrypted="sealed",
                  refreshed_at=datetime.now(timezone.utc), row_count=1)
    told = json.dumps(datasets._read(row, person("datasets:read")).model_dump(mode="json"))
    assert "api.example.com" not in told and "sealed" not in told
    assert "sealed" not in json.dumps(datasets._read(row, person("datasets:update")).model_dump(mode="json"))


# --- what one organisation's outside server can do to the others -------------------


def fake_server(feed):
    """A server on this machine that says whatever `feed` does; its port."""
    door = socket.create_server(("127.0.0.1", 0), backlog=50)

    def one(conn):
        try:
            feed(conn)
        except OSError:
            pass
        finally:
            conn.close()

    def loop():
        while True:
            try:
                conn, _ = door.accept()
            except OSError:
                return
            threading.Thread(target=one, args=(conn,), daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()
    return door.getsockname()[1]


def drip(conn):
    conn.sendall(b"\xff\xff\xff\x00")  # "a packet of 16 MB follows"
    while True:
        conn.sendall(b"a")
        time.sleep(0.05)


def flood(conn):
    conn.sendall(b"\xff\xff\xff\x00")
    while True:
        conn.sendall(b"a" * 65536)


@pytest.fixture
def this_machine(monkeypatch):
    monkeypatch.setattr(safe_http.Env, "CONNECTORS_ALLOW_PRIVATE_URLS", True)


@pytest.mark.parametrize("feed, code", [(drip, "timeout"), (flood, "too_large")], ids=["drip", "flood"])
def test_a_server_that_never_ends_is_ended(this_machine, monkeypatch, feed, code):
    monkeypatch.setattr(external, "MAX_ANSWER_BYTES", 1024 * 1024)
    target = external.Target("mysql", "127.0.0.1", fake_server(feed), "d", "u", "p", "t", False)
    began = time.monotonic()
    with pytest.raises(external.Failure) as said:
        external.columns_of(target, seconds=1)
    assert said.value.code == code and time.monotonic() - began < 4


def test_an_organisation_s_calls_are_refused_at_once_past_its_turns():
    began = time.monotonic()
    with ExitStack() as held:
        for _ in range(datasets.AT_ONCE):
            held.enter_context(datasets._turn(1))
        with pytest.raises(AppError) as said, datasets._turn(1):
            pass
        assert (said.value.status_code, said.value.code) == (503, "datasets.outside_busy")
        with datasets._turn(2):  # nobody else's business
            pass
        for other in range(3, 3 + (datasets.IN_ALL - datasets.AT_ONCE) // datasets.AT_ONCE):
            for _ in range(datasets.AT_ONCE):
                held.enter_context(datasets._turn(other))
        with pytest.raises(AppError), datasets._turn(99):
            pass
    assert datasets._turns == {} and time.monotonic() - began < 1


def workbook(rows):
    book = Workbook(write_only=True)
    sheet = book.create_sheet()
    for row in rows:
        sheet.append(row)
    data = io.BytesIO()
    book.save(data)
    return data.getvalue()


def test_a_small_file_that_holds_far_too_much(monkeypatch):
    texts = workbook([["a", "b"]] + [["x" * 500] * 2] * 100)
    monkeypatch.setattr(reader, "MAX_CHARACTERS", 50_000)
    with pytest.raises(AppError) as said:
        reader.read_file("a.xlsx", texts)
    assert said.value.code == "imports.too_much"
    monkeypatch.setattr("modules.imports.service.MAX_UNPACKED_BYTES", 1000)
    with pytest.raises(AppError) as said:
        reader.read_file("a.xlsx", texts)
    assert said.value.code == "imports.unpacks_too_large"
    monkeypatch.setattr(reader, "MAX_CELLS", 3)
    with pytest.raises(AppError) as said:
        reader.read_file("a.csv", b"a,b\n1,2\n3,4\n")
    assert said.value.code == "datasets.too_much"


# --- what is left when a source goes -----------------------------------------------


@pytest.mark.parametrize("who, opens", [
    (person("dashboards:read", admin=True), True),
    (person("dashboards:read", "submissions:read"), False),
])
def test_a_dashboard_whose_source_was_deleted_is_still_an_admin_s(monkeypatch, who, opens):
    monkeypatch.setattr(others, "visible_keys", lambda db, employee: set())
    monkeypatch.setattr(dashboards, "_visible_forms", lambda db, employee, ids: None)
    monkeypatch.setattr(dashboards.repository, "shared_with", lambda db, ids, organisation_id, **who: {})
    row = Dashboard(form_ids=[], source_keys=["dataset:5"], created_by=None, definition={"filters": [], "widgets": [
        {"id": "w", "x": 0, "y": 0, "w": 6, "h": 4, "chart": {"query": {"source": {"type": "dataset", "dataset_id": 5}}}}]})
    visible = dashboards._visible(None, who, [row])
    assert dashboards._opens(row, visible, who) is opens
    assert dashboards._hides(row, visible) is not opens  # an admin may take the chart out, or delete it


def test_a_chart_that_finds_a_column_gone_marks_the_dataset(monkeypatch):
    row = dataset("postgres", secret_encrypted="sealed", organisation_id=MINE)
    now = [c for c in row.columns if c["key"] != "city"]
    monkeypatch.setattr(datasets_repository, "get", lambda db, id_, org, lock=False: row)
    monkeypatch.setattr(datasets, "target_of", lambda row: None)
    monkeypatch.setattr(external, "columns_of", lambda target, seconds: now)
    db = SimpleNamespace(rollback=lambda: None, commit=lambda: None)
    datasets.note_changed(db, 5, person("datasets:read"))
    assert [(d["key"], d["problem"]) for d in row.drift] == [("city", "missing")]
    assert len(row.columns) == 3  # so that it is asked again, and comes back by itself

    def gone(target, seconds):
        raise external.Failure("changed")

    monkeypatch.setattr(external, "columns_of", gone)
    datasets.note_changed(db, 5, person("datasets:read"))
    assert len(row.drift) == 3 and len(row.columns) == 3

    monkeypatch.setattr(external, "columns_of", lambda target, seconds: dataset().columns)
    datasets.note_changed(db, 5, person("datasets:read"))
    assert row.drift == []


def test_a_row_far_to_the_right_or_far_down_costs_little():
    book = Workbook()
    book.active.append(["a", "b"])
    book.active.append([1, 2])
    for line in range(3, 1500):
        book.active.cell(line, 16384, "x")
    data = io.BytesIO()
    book.save(data)
    began = time.monotonic()
    assert len(reader.read_file("a.xlsx", data.getvalue()).rows) == 1
    assert time.monotonic() - began < 2
    book.active.cell(1_048_576, 1, "x")
    data = io.BytesIO()
    book.save(data)
    with pytest.raises(AppError) as said:
        reader.read_file("a.xlsx", data.getvalue())
    assert said.value.code == "imports.too_much"
