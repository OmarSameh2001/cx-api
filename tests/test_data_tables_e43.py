"""E4.3: links between data tables, labels, versions, usage by workflows,
Excel import and export, who may learn what from each, and the locks."""

import copy
import io
import json
import re
from datetime import date, datetime

import pytest
from openpyxl import Workbook, load_workbook

from modules.audit.model import AuditEvent
from modules.data_tables import repository, service, spreadsheets, values
from modules.data_tables.dto import WorkflowUse
from modules.data_tables.model import DataTable, DataTableRow, DataTableVersion
from modules.roles import repository as roles_repository
from modules.schemas.dto import Table
from modules.workflows import repository as workflows_repository
from tests.test_data_tables_e34 import (
    ADMIN, MINE, OTHER, OTHER_ADMIN, OUTSIDER, READER, THEIRS, WRITER, Recorder, Store, user,
)
from tests.test_rls import render

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
# tables: 1 Suppliers (READER, WRITER), 2 Orders (WRITER only) linking to 1, 3 the other organisation's
SUPPLIERS, ORDERS, FOREIGN = 1, 2, 3
SUPPLIER_COLUMNS = [
    {"key": "rating", "type": "number"},
    {"key": "name", "type": "text", "required": True},
    {"key": "secret", "type": "text"},
]
ORDER_COLUMNS = [
    {"key": "code", "type": "text", "required": True},
    {"key": "supplier", "type": "link", "table_id": SUPPLIERS},
    {"key": "amount", "type": "number"},
    {"key": "paid", "type": "boolean"},
    {"key": "due", "type": "date"},
    {"key": "at", "type": "datetime"},
]


class LinkedStore(Store):
    def get_tables(self, db, table_ids, organisation_id):
        return {i: t for i in table_ids if (t := self.get_table(db, i, organisation_id)) is not None}

    def existing_rows(self, db, table_id, organisation_id, row_ids, *, hold):
        self.calls.append(("links", table_id, organisation_id, list(row_ids), hold))
        return {r.id for r in self._of(table_id, organisation_id)} & set(row_ids)

    def rows_with(self, db, table_id, organisation_id, key, wanted, *, lock=False, trimmed=False):
        self.calls.append(("match", organisation_id, key, lock))

        def value(row):
            found = row.id if key == "id" else row.data.get(key)
            return found.strip() if trimmed and found is not None else found

        return [r for r in self._of(table_id, organisation_id) if value(r) in wanted]

    def texts_of(self, db, table_id, organisation_id, row_ids, key, *, limit):
        return {r.id: (r.data.get(key) or "")[:limit] or None for r in self._of(table_id, organisation_id)
                if r.id in row_ids}

    def list_versions(self, db, table_id, organisation_id, *, limit, offset):
        found = [v for v in self.versions if v[0] == table_id and self.tables[table_id].organisation_id == organisation_id]
        rows = [DataTableVersion(number=i, definition=d, changed_by=by, created_at=self.tables[table_id].created_at)
                for i, (_, d, by) in enumerate(found, start=1)]
        return rows[::-1][offset:offset + limit], len(rows)

    def rows_after(self, db, table_id, organisation_id, *, after, limit):
        return [(r.id, r.data) for r in self._of(table_id, organisation_id) if r.id > after][:limit]

    def add_rows(self, db, rows):
        for row in rows:
            self.add(db, row)


@pytest.fixture
def store(monkeypatch):
    store = LinkedStore()
    for name in ("lock_table", "get_table", "get_tables", "get_by_name", "list_tables", "add", "delete", "get_row",
                 "count_rows", "any_row", "list_rows", "add_version", "list_versions", "linking_columns", "is_linked",
                 "existing_rows", "rows_with", "texts_of", "rows_after", "add_rows", "forget_sources"):
        monkeypatch.setattr(repository, name, getattr(store, name))
    monkeypatch.setattr(workflows_repository, "versions_in_use", lambda db, organisation_id: [])
    monkeypatch.setattr("modules.dashboards.repository.forget_source", lambda db, organisation_id, key: None)
    monkeypatch.setattr(service.employees_repository, "names_in_organisation",
                        lambda db, ids, organisation_id: {1: "Mona Adel"} if organisation_id == MINE else {})
    roles = {MINE: {READER, WRITER, OUTSIDER}, OTHER: {THEIRS}}
    monkeypatch.setattr(roles_repository, "ids_in_organisation",
                        lambda db, ids, organisation_id: set(ids) & roles[organisation_id])
    return store


def make(client, name, columns, *, read=(), write=(), headers=ADMIN):
    return client.post("/data-tables", headers=headers, json={"name": name, "definition": {
        "columns": columns, "access": {"read": list(read), "write": list(write)}}})


def add(client, table, data, headers=ADMIN):
    return client.post(f"/data-tables/{table}/rows", headers=headers, json={"data": data})


def change(client, table, columns, *, headers=ADMIN, query="", access=None):
    now = client.get(f"/data-tables/{table}", headers=headers).json()
    definition = {"columns": columns, "access": access or now["definition"]["access"]}
    return client.patch(f"/data-tables/{table}{query}", headers={**headers, "If-Match": now["etag"]},
                        json={"definition": definition})


@pytest.fixture
def world(client, store):
    """Suppliers 1 and 2; order 3 links to supplier 1; row 4 is the other organisation's."""
    assert make(client, "Suppliers", SUPPLIER_COLUMNS, read=[READER], write=[WRITER]).status_code == 201
    assert make(client, "Orders", ORDER_COLUMNS, write=[WRITER]).status_code == 201
    assert make(client, "Theirs", SUPPLIER_COLUMNS, headers=OTHER_ADMIN).status_code == 201
    assert add(client, SUPPLIERS, {"name": "Acme", "secret": "Zanzibar"}).status_code == 201
    assert add(client, SUPPLIERS, {"name": "Bolts Ltd"}).status_code == 201
    assert add(client, ORDERS, {"code": "A1", "supplier": 1}).status_code == 201
    assert add(client, FOREIGN, {"name": "Foreign"}, headers=OTHER_ADMIN).status_code == 201
    store.calls.clear()
    return store


def refusal(res):
    return res.status_code, res.json()["error"]


def book(header, *lines) -> bytes:
    out, wb = io.BytesIO(), Workbook()
    wb.active.title = "data"
    for line in (header, *lines):
        wb.active.append(list(line))
    wb.save(out)
    return out.getvalue()


def upload(client, table, content, *, headers=ADMIN, **form):
    return client.post(f"/data-tables/{table}/import", headers=headers, data=form,
                       files={"file": ("f.xlsx", content, XLSX)})


def problems(res):
    assert res.status_code == 200, res.text
    return [(e["row"], e["column"], e["code"]) for e in res.json()["errors"]]


def logged(db, action):
    return [e for e in db.added if isinstance(e, AuditEvent) and e.action == action]


# --- isolation of the new endpoints --------------------------------------------------

NEW = [("GET", "/versions"), ("GET", "/usage"), ("GET", "/import/template"), ("POST", "/import"), ("GET", "/export")]


def call(client, method, path, headers):
    if method == "POST":
        return client.post(path, headers=headers, data={"commit": "true"},
                           files={"file": ("f.xlsx", book(["code"], ["hacked"]), XLSX)})
    return client.get(path, headers=headers)


@pytest.mark.parametrize("method, path", NEW)
def test_another_organisation_s_table_is_not_there(client, db, world, method, path):
    before = (copy.deepcopy({i: r.data for i, r in world.rows.items()}), db.commits, len(db.added))
    res = call(client, method, f"/data-tables/{ORDERS}{path}", OTHER_ADMIN)
    missing = call(client, method, f"/data-tables/999{path}", OTHER_ADMIN)
    assert refusal(res) == refusal(missing) == (404, "data_tables.not_found") and res.json() == missing.json()
    assert ({i: r.data for i, r in world.rows.items()}, db.commits, len(db.added)) == before
    assert {c[1] for c in world.calls} == {OTHER}


@pytest.mark.parametrize("method, path", NEW)
def test_a_colleague_without_access_gets_the_same(client, world, method, path):
    hidden = user(READER, "data_tables:read", "data_tables:delete")  # Orders names only WRITER
    res = call(client, method, f"/data-tables/{ORDERS}{path}", hidden)
    # versions are only for who manages tables, whichever table it is
    assert res.status_code == (403 if path == "/versions" else 404)
    nobody = user(WRITER, "forms:read")
    assert call(client, method, f"/data-tables/{ORDERS}{path}", nobody).status_code == 403
    assert call(client, method, f"/data-tables/{ORDERS}{path}", {}).status_code == 401
    assert len(world.rows) == 4


def test_what_a_reader_and_a_writer_may_do(client, world):
    reader, writer = user(READER), user(WRITER)
    for who, importing in ((reader, 403), (writer, 200)):
        assert call(client, "GET", f"/data-tables/{SUPPLIERS}/export", who).status_code == 200
        assert call(client, "GET", f"/data-tables/{SUPPLIERS}/import/template", who).status_code == 200
        for commit in ("false", "true"):
            res = upload(client, SUPPLIERS, book(["name"], ["New"]), headers=who, commit=commit)
            assert res.status_code == importing
        # history and workflows are not for who only works with the rows
        assert call(client, "GET", f"/data-tables/{SUPPLIERS}/versions", who).status_code == 403
        assert call(client, "GET", f"/data-tables/{SUPPLIERS}/usage", who).status_code == 403


# --- link columns --------------------------------------------------------------------


def test_a_link_and_only_a_link_names_a_table():
    assert Table(columns=[{"key": "a", "type": "link", "table_id": 1}]).columns[0].table_id == 1
    for column in ({"key": "a", "type": "link"}, {"key": "a", "type": "text", "table_id": 1},
                   {"key": "a", "type": "link", "table_id": 0}, {"key": "a", "type": "link", "table_id": "1"}):
        with pytest.raises(ValueError):
            Table(columns=[column])


def test_columns_without_a_link_are_stored_as_before():
    [column] = Table(columns=[{"key": "a", "type": "text"}]).to_json()["columns"]
    assert column == {"key": "a", "label": "", "type": "text", "required": False}


@pytest.mark.parametrize("target", [FOREIGN, 999])
def test_a_column_can_t_link_to_a_table_that_isn_t_the_caller_s(client, world, target):
    link = {"key": "x", "type": "link", "table_id": target}
    created = make(client, "New", [link])
    changed = change(client, ORDERS, [*ORDER_COLUMNS, link])
    assert refusal(created) == refusal(changed) == (422, "data_tables.link_table_not_found")
    # the same words for one that is someone else's and one that is nowhere
    assert created.json()["detail"] == "x links to a data table that doesn't exist"
    assert len(world.tables) == 3


def test_a_link_needs_the_editor_to_read_the_target(client, world, monkeypatch):
    """Whoever manages tables reads them all today; the rule holds without that."""
    may = service._may
    monkeypatch.setattr(service, "_may", lambda row, employee, kind: row.id != SUPPLIERS and may(row, employee, kind))
    res = make(client, "New", [{"key": "x", "type": "link", "table_id": SUPPLIERS}])
    assert refusal(res) == (422, "data_tables.link_table_not_found")


@pytest.mark.parametrize("table, columns, held", [
    (SUPPLIERS, [*SUPPLIER_COLUMNS, {"key": "last", "type": "link", "table_id": ORDERS}],
     [(SUPPLIERS, False), (ORDERS, True)]),
    (ORDERS, ORDER_COLUMNS, [(SUPPLIERS, True), (ORDERS, False)]),
    # a link to itself doesn't loosen its own lock
    (ORDERS, [{"key": "me", "type": "link", "table_id": ORDERS}], [(ORDERS, False)]),
])
def test_the_tables_are_held_in_order_of_id(client, world, monkeypatch, table, columns, held):
    """Two tables made to link to each other at once mustn't wait in a circle."""
    locks = []
    monkeypatch.setattr(repository, "lock_table",
                        lambda db, table_id, organisation_id, *, shared=False: locks.append((table_id, shared)))
    change(client, table, columns)
    assert locks == held


@pytest.mark.parametrize("columns, code", [
    # a number that happens to be a row's id was never held as one
    ([{**c, "type": "link", "table_id": SUPPLIERS} if c["key"] == "amount" else c for c in ORDER_COLUMNS], "column_in_use"),
    ([{**c, "table_id": ORDERS} if c["key"] == "supplier" else c for c in ORDER_COLUMNS], "column_in_use"),
    ([{"key": "supplier", "type": "number"} if c["key"] == "supplier" else c for c in ORDER_COLUMNS], "column_in_use"),
    ([c for c in ORDER_COLUMNS if c["key"] != "supplier"], "column_in_use"),
])
def test_a_link_s_column_changes_only_while_it_is_empty(client, world, columns, code):
    assert client.patch(f"/data-tables/{ORDERS}/rows/3", headers=ADMIN, json={"data": {"amount": 1}}).status_code == 200
    assert refusal(change(client, ORDERS, columns)) == (409, f"data_tables.{code}")
    client.delete(f"/data-tables/{ORDERS}/rows/3", headers=ADMIN)
    assert change(client, ORDERS, columns).status_code == 200


# --- links in rows -------------------------------------------------------------------


@pytest.mark.parametrize("value, code", [
    (True, "not_link"), ("1", "not_link"), (1.0, "not_link"), (0, "not_link"), (-1, "not_link"), (2 ** 31, "not_link"),
    (999, "link_not_found"),
    (3, "link_not_found"),  # a row, but of another table
    (4, "link_not_found"),  # another organisation's
])
def test_a_link_names_a_row_of_its_table(client, world, value, code):
    for res in (add(client, ORDERS, {"code": "B", "supplier": value}),
                client.patch(f"/data-tables/{ORDERS}/rows/3", headers=ADMIN, json={"data": {"supplier": value}})):
        assert refusal(res) == (422, f"data_tables.{code}")
    assert len(world.rows) == 4 and world.rows[3].data["supplier"] == 1


def test_an_unreadable_table_s_rows_read_as_missing(client, world):
    # WRITER writes Orders, and loses Suppliers
    assert change(client, SUPPLIERS, SUPPLIER_COLUMNS, access={"read": [READER], "write": []}).status_code == 200
    writer = user(WRITER)
    there = add(client, ORDERS, {"code": "B", "supplier": 2}, writer)
    missing = add(client, ORDERS, {"code": "B", "supplier": 999}, writer)
    assert refusal(there) == (422, "data_tables.link_not_found") and there.json() == missing.json()
    # the link that is there may stay, and may go
    path = f"/data-tables/{ORDERS}/rows/3"
    same = client.patch(path, headers=writer, json={"data": {"supplier": 1, "amount": 5}})
    assert same.status_code == 200 and same.json()["data"] == {"code": "A1", "supplier": 1, "amount": 5}
    assert client.patch(path, headers=writer, json={"data": {"supplier": None}}).status_code == 200


def test_the_linked_row_is_held_while_the_link_is_saved(client, world):
    add(client, ORDERS, {"code": "B", "supplier": 2})
    assert ("links", SUPPLIERS, MINE, [2], True) in world.calls
    world.calls.clear()
    # nothing to hold for a link that stays
    client.patch(f"/data-tables/{ORDERS}/rows/3", headers=ADMIN, json={"data": {"amount": 1}})
    assert not [c for c in world.calls if c[0] == "links"]


def test_a_linked_row_can_t_be_deleted(client, db, world):
    path = f"/data-tables/{SUPPLIERS}/rows/1"
    # the same for WRITER, who sees Orders, and for who doesn't: it never says what links
    change(client, ORDERS, ORDER_COLUMNS, access={"read": [], "write": []})
    for who in (ADMIN, user(WRITER)):
        res = client.delete(path, headers=who)
        assert refusal(res) == (409, "data_tables.row_linked") and "Orders" not in res.text
    assert ("row", MINE, "delete") in world.calls and 1 in world.rows
    assert client.delete(f"/data-tables/{SUPPLIERS}/rows/2", headers=ADMIN).status_code == 204
    assert client.delete(f"/data-tables/{ORDERS}/rows/3", headers=ADMIN).status_code == 204
    assert client.delete(path, headers=ADMIN).status_code == 204


def test_a_table_others_link_to_can_t_be_deleted(client, world):
    res = client.delete(f"/data-tables/{SUPPLIERS}?confirm=true", headers=ADMIN)
    assert refusal(res) == (409, "data_tables.table_linked") and "Orders" not in res.text
    assert client.delete(f"/data-tables/{ORDERS}", headers=ADMIN).status_code == 204
    assert client.delete(f"/data-tables/{SUPPLIERS}", headers=ADMIN).status_code == 204


def test_rows_and_tables_may_link_to_themselves(client, world):
    parent = {"key": "parent", "type": "link", "table_id": ORDERS}
    assert change(client, ORDERS, [*ORDER_COLUMNS, parent]).status_code == 200
    path = f"/data-tables/{ORDERS}/rows"
    assert client.patch(f"{path}/3", headers=ADMIN, json={"data": {"parent": 3}}).status_code == 200
    child = add(client, ORDERS, {"code": "B", "parent": 3}).json()["id"]
    assert refusal(client.delete(f"{path}/3", headers=ADMIN)) == (409, "data_tables.row_linked")
    assert client.delete(f"{path}/{child}", headers=ADMIN).status_code == 204
    # only its own link is left
    assert client.delete(f"{path}/3", headers=ADMIN).status_code == 204
    assert client.delete(f"/data-tables/{ORDERS}", headers=ADMIN).status_code == 204


# --- labels --------------------------------------------------------------------------


def test_a_label_is_the_first_text_and_only_when_asked(client, world):
    path = f"/data-tables/{ORDERS}/rows"
    assert client.get(path, headers=ADMIN).json()["items"][0]["labels"] is None
    for row in (client.get(f"{path}?expand=true", headers=user(WRITER)).json()["items"][0],
                client.get(f"{path}/3?expand=true", headers=user(WRITER)).json()):
        assert row["data"]["supplier"] == 1 and row["labels"] == {"supplier": "Acme"}
        assert "Zanzibar" not in json.dumps(row)


def test_no_label_from_a_table_the_caller_can_t_read(client, world):
    assert change(client, SUPPLIERS, SUPPLIER_COLUMNS, access={"read": [], "write": []}).status_code == 200
    for path in (f"/data-tables/{ORDERS}/rows", f"/data-tables/{ORDERS}/rows/3"):
        res = client.get(f"{path}?expand=true", headers=user(WRITER))
        row = res.json()["items"][0] if "items" in res.json() else res.json()
        assert row["data"]["supplier"] == 1 and row["labels"] == {} and "Acme" not in res.text


def test_a_table_without_text_gives_an_empty_label(client, world):
    make(client, "Numbers", [{"key": "n", "type": "number"}])
    number = add(client, 4, {"n": 7}).json()["id"]
    make(client, "Uses", [{"key": "n", "type": "link", "table_id": 4}])
    used = add(client, 5, {"n": number}).json()["id"]
    row = client.get(f"/data-tables/5/rows/{used}?expand=true", headers=ADMIN).json()
    assert row["labels"] == {"n": None} and row["data"] == {"n": number}


def test_filters_on_a_link(client, world):
    path = f"/data-tables/{ORDERS}/rows"
    res = client.get(path, headers=ADMIN, params={
        "filter": ["supplier:eq:1", "supplier:ne:2", "supplier:empty:false"], "sort": "supplier"})
    assert res.status_code == 200
    asked = world.listed[-1][2]
    assert [(f.op, f.value) for f in asked["filters"]] == [("eq", 1), ("ne", 2), ("empty", False)]
    assert asked["sort"] == ("supplier", "link")
    for bad in ("supplier:lt:3", "supplier:contains:1", "supplier:eq:Acme", "supplier:eq:0", "supplier:eq:1.0",
                "supplier:eq:99999999999", "supplier:eq:٣"):
        assert refusal(client.get(path, headers=ADMIN, params={"filter": bad})) == (422, "data_tables.bad_filter"), bad


# --- versions ------------------------------------------------------------------------


def test_each_change_of_the_definition_is_a_version(client, db, world):
    path = f"/data-tables/{ORDERS}/versions"
    note = {"key": "note", "type": "text"}
    assert change(client, ORDERS, [*ORDER_COLUMNS, note]).status_code == 200
    assert change(client, ORDERS, [*ORDER_COLUMNS, note]).status_code == 200  # the same again
    now = client.get(f"/data-tables/{ORDERS}", headers=ADMIN).json()
    assert client.patch(f"/data-tables/{ORDERS}", headers={**ADMIN, "If-Match": now["etag"]},
                        json={"name": "Purchases"}).status_code == 200
    res = client.get(path, headers=ADMIN).json()
    assert res["total"] == 2 and [v["number"] for v in res["items"]] == [2, 1]
    assert set(res["items"][0]) == {"number", "definition", "changed_by", "changed_by_name", "created_at"}
    assert res["items"][0]["definition"] == now["definition"] and res["items"][0]["changed_by"] == 1
    assert res["items"][0]["changed_by_name"] == "Mona Adel"
    assert "note" not in [c["key"] for c in res["items"][1]["definition"]["columns"]]
    assert client.get(f"{path}?limit=1&offset=1", headers=ADMIN).json()["items"][0]["number"] == 1
    assert [e.data.get("version") for e in logged(db, "data_table.updated")] == [2, None]


# --- workflows that use a table ------------------------------------------------------


@pytest.fixture
def used(monkeypatch):
    asked = []

    def users(db, table_id, organisation_id):
        asked.append((table_id, organisation_id))
        return [WorkflowUse(id=70, name="Hush approval", columns=["amount"]),
                WorkflowUse(id=71, name="Other", columns=["code"])]

    monkeypatch.setattr(service, "column_users", users)
    return asked


AMOUNT_GONE = [c for c in ORDER_COLUMNS if c["key"] != "amount"]


@pytest.mark.parametrize("columns", [
    AMOUNT_GONE,
    [*AMOUNT_GONE, {"key": "total", "type": "number"}],
    [*AMOUNT_GONE, {"key": "amount", "type": "text"}],
    [*AMOUNT_GONE, {"key": "amount", "type": "link", "table_id": SUPPLIERS}],
])
def test_a_change_of_a_column_a_workflow_uses_asks_first(client, db, world, used, columns):
    res = change(client, ORDERS, columns)
    assert refusal(res) == (409, "data_tables.used_by_workflows")
    assert "(1)" in res.json()["detail"] and "Hush" not in res.text
    assert len(world.versions) == 3
    assert change(client, ORDERS, columns, query="?confirm=true").status_code == 200
    assert used[-1] == (ORDERS, MINE)
    assert logged(db, "data_table.updated")[-1].data["workflows_affected"] == 1


def test_other_changes_don_t_ask(client, world, used):
    relabelled = [{**c, "label": "Total"} if c["key"] == "amount" else c for c in ORDER_COLUMNS]
    assert change(client, ORDERS, [*relabelled, {"key": "note", "type": "text"}]).status_code == 200
    assert change(client, ORDERS, [*relabelled]).status_code == 200  # removes only what nothing uses


def test_deleting_a_used_table_asks_first(client, world, used):
    res = client.delete(f"/data-tables/{ORDERS}", headers=ADMIN)
    assert refusal(res) == (409, "data_tables.used_by_workflows") and "Hush" not in res.text
    assert client.delete(f"/data-tables/{ORDERS}?confirm=true", headers=ADMIN).status_code == 204


def test_confirm_does_not_lose_values(client, world, used):
    client.patch(f"/data-tables/{ORDERS}/rows/3", headers=ADMIN, json={"data": {"amount": 1}})
    assert refusal(change(client, ORDERS, AMOUNT_GONE, query="?confirm=true")) == (409, "data_tables.column_in_use")


def test_usage_names_workflows_only_to_who_may_see_them(client, world, used):
    path = f"/data-tables/{ORDERS}/usage"
    res = client.get(path, headers=ADMIN)
    assert res.json() == {"count": 2, "workflows": []} and "Hush" not in res.text
    res = client.get(path, headers=user(None, "data_tables:update", "workflows:read"))
    assert res.json()["workflows"][0] == {"id": 70, "name": "Hush approval", "columns": ["amount"]}
    # may delete tables and read this one
    assert client.get(path, headers=user(WRITER, "data_tables:read", "data_tables:delete")).json()["count"] == 2


# --- import --------------------------------------------------------------------------


def test_the_template_has_the_columns_and_help(client, world):
    change(client, ORDERS, [{**c, "label": "=1+1"} if c["key"] == "amount" else c for c in ORDER_COLUMNS])
    res = client.get(f"/data-tables/{ORDERS}/import/template", headers={**user(WRITER), "Accept-Language": "ar"})
    assert res.status_code == 200 and res.headers["content-type"] == XLSX
    wb = load_workbook(io.BytesIO(res.content))
    assert [c.value for c in wb["data"][1]] == [c["key"] for c in ORDER_COLUMNS] and wb["data"].max_row == 1
    helped = {line[0].value: line[2] for line in wb["help"].iter_rows(min_row=2)}
    assert set(helped) == {*(c["key"] for c in ORDER_COLUMNS), "id"}
    assert helped["amount"].data_type == "s" and helped["amount"].value.startswith("=1+1: ")
    # the other table isn't named, only that there is one
    assert "Suppliers" not in str([c.value for c in helped.values()])


def test_a_preview_saves_nothing(client, db, world):
    commits, entries = db.commits, len(db.added)
    res = upload(client, ORDERS, book(["code", "supplier"], ["B", 1], ["C", None]))
    assert problems(res) == []
    assert {k: v for k, v in res.json().items() if k != "errors"} == {
        "kind": "data_table", "rows": 2, "created": 2, "updated": 0, "unchanged": 0, "committed": False}
    assert (db.commits, len(db.added), len(world.rows)) == (commits, entries, 4)
    assert ("links", SUPPLIERS, MINE, [1], False) in world.calls


def test_a_clean_file_is_saved_by_type(client, db, world):
    commits = db.commits
    content = book(
        ["code", "supplier", "amount", "paid", "due", "at"],
        ["B", 2, 2.5, True, date(2026, 1, 31), datetime(2026, 1, 31, 14, 0)],
        [7, "2", "3", "no", "2026-02-01", "2026-01-31T14:00:00+02:00"],
    )
    res = upload(client, ORDERS, content, headers=user(WRITER), commit="true")
    assert problems(res) == [] and res.json()["committed"] is True and db.commits == commits + 1
    assert [world.rows[i].data for i in (5, 6)] == [
        {"code": "B", "supplier": 2, "amount": 2.5, "paid": True, "due": "2026-01-31", "at": "2026-01-31T14:00:00.000000Z"},
        {"code": "7", "supplier": 2, "amount": 3, "paid": False, "due": "2026-02-01", "at": "2026-01-31T12:00:00.000000Z"},
    ]
    row = world.rows[5]
    assert (row.organisation_id, row.table_id, row.created_by, row.updated_by) == (MINE, ORDERS, 2, 2)
    [event] = logged(db, "data_table.imported")
    assert event.data == {"title": "Orders", "rows": 2, "created": 2, "updated": 0, "key_column": None}
    assert (event.organisation_id, event.entity_id) == (MINE, ORDERS)
    assert ("links", SUPPLIERS, MINE, [2], True) in world.calls


def test_every_problem_is_located_and_nothing_is_saved(client, db, world):
    commits = db.commits
    content = book(
        ["code", "supplier", "amount", "paid", "due", "at"],
        ["ok"], [None, 1], ["c", "Acme"], ["d", 999], ["e", 4], ["f", 3], ["g", None, "x"], ["h", None, True],
        ["i", None, None, "maybe"], ["j", None, None, None, "31/01/2026"], ["k", None, None, None, None, "noon"],
        ["x" * (values.MAX_TEXT + 1)],
    )
    res = upload(client, ORDERS, content, commit="true")
    assert problems(res) == [
        (3, "code", "imports.required"), (4, "supplier", "data_tables.not_link"),
        # missing, another organisation's and another table's: all the same
        *((n, "supplier", "data_tables.link_not_found") for n in (5, 6, 7)),
        (8, "amount", "data_tables.not_number"), (9, "amount", "data_tables.not_number"),
        (10, "paid", "imports.invalid_yes_no"), (11, "due", "data_tables.not_date"),
        (12, "at", "data_tables.not_datetime"), (13, "code", "data_tables.text_too_long"),
    ]
    assert {e["message"] for e in res.json()["errors"][2:5]} == {"supplier names a row that doesn't exist"}
    assert res.json()["committed"] is False and len(world.rows) == 4 and db.commits == commits


def test_an_import_does_not_tell_rows_of_an_unreadable_table(client, world):
    change(client, SUPPLIERS, SUPPLIER_COLUMNS, access={"read": [], "write": []})
    res = upload(client, ORDERS, book(["code", "supplier"], ["B", 2], ["C", 999]), headers=user(WRITER))
    one, other = res.json()["errors"]
    assert one["code"] == "data_tables.link_not_found" and {**one, "row": 0} == {**other, "row": 0}


def test_columns_are_matched_by_their_exact_key(client, world):
    res = upload(client, ORDERS, book(["Code", "ghost"], ["a", "b"]))
    assert problems(res) == [(1, "Code", "imports.unknown_column"), (1, "ghost", "imports.unknown_column"),
                             (1, "code", "imports.missing_column")]


def test_a_key_column_updates_the_rows_it_matches(client, db, world):
    add(client, ORDERS, {"code": "Z", "amount": 1})
    content = book(["code", "amount"], ["A1", 9], ["Z", 1.0], ["new", None])
    res = upload(client, ORDERS, content, commit="true", key_column="code")
    assert problems(res) == []
    assert [res.json()[k] for k in ("created", "updated", "unchanged")] == [1, 1, 1]
    # empty cells and missing columns keep what is there
    assert world.rows[3].data == {"code": "A1", "supplier": 1, "amount": 9}
    assert world.rows[6].data == {"code": "new"}
    # what a workflow had written there is theirs now: only the column that changed
    assert world.forgotten == [(MINE, [3], {"amount"})]
    # alone on the table, so two files can't both add what neither found
    assert ("lock", MINE, False) in world.calls and ("match", MINE, "code", True) in world.calls
    assert not [c for c in world.calls if c[0] == "links"]
    assert logged(db, "data_table.imported")[0].data["key_column"] == "code"


def test_a_key_that_is_not_clear_is_a_problem(client, world):
    add(client, ORDERS, {"code": "A1"})
    res = upload(client, ORDERS, book(["code", "amount"], ["A1", 1], [None, 2], ["b", 1], ["b", 2]), key_column="code")
    assert problems(res) == [(2, "code", "data_tables.key_ambiguous"), (3, "code", "imports.required"),
                             (5, "code", "imports.duplicate_in_file")]
    for bad in ("ghost", "paid"):
        res = upload(client, ORDERS, book(["code"], ["b"]), key_column=bad)
        assert refusal(res) == (422, "data_tables.bad_key_column")


def test_new_rows_of_a_keyed_file_need_their_required_columns(client, world):
    res = upload(client, ORDERS, book(["amount"], [5]), key_column="amount")
    assert problems(res) == [(2, "code", "imports.required")]


def test_ids_match_only_this_table_s_rows(client, world):
    content = book(["id", "code"], [3, "A2"], [1, "x"], [4, "x"], [999, "x"], [None, "new"])
    res = upload(client, ORDERS, content, key_column="id")
    missing = res.json()["errors"]
    assert problems(res) == [(n, "id", "data_tables.row_not_found") for n in (3, 4, 5)]
    assert len({e["message"] for e in missing}) == 1
    res = upload(client, ORDERS, book(["id", "code"], [3, "A2"], [None, "new"]), key_column="id", commit="true")
    assert (res.json()["created"], res.json()["updated"]) == (1, 1)
    assert world.rows[3].data == {"code": "A2", "supplier": 1} and world.rows[5].data == {"code": "new"}
    # not the key: ids say nothing, so these are new rows
    res = upload(client, ORDERS, book(["id", "code"], [3, "A3"]))
    assert res.json()["created"] == 1


def test_a_file_over_the_limits_or_not_a_workbook(client, world, monkeypatch):
    assert refusal(upload(client, ORDERS, b"nope")) == (422, "imports.not_a_workbook")
    assert refusal(upload(client, ORDERS, b"x" * (2 * 1024 * 1024 + 1))) == (413, "imports.too_large")
    monkeypatch.setattr("modules.imports.service.MAX_ROWS", 1)
    assert refusal(upload(client, ORDERS, book(["code"], ["a"], ["b"]))) == (422, "imports.too_many_rows")
    assert problems(upload(client, ORDERS, book(["code"]))) == [(None, None, "imports.empty")]


# --- export --------------------------------------------------------------------------


def test_an_export_holds_this_table_only_and_is_logged(client, db, world):
    res = client.get(f"/data-tables/{ORDERS}/export", headers=user(WRITER))
    assert res.headers["cache-control"] == "no-store" and res.headers["content-type"] == XLSX
    wb = load_workbook(io.BytesIO(res.content))
    assert wb.sheetnames == ["data"]
    assert [[c.value for c in line] for line in wb["data"].iter_rows()] == [
        ["id", "code", "supplier", "amount", "paid", "due", "at"], [3, "A1", 1, None, None, None, None]]
    [event] = logged(db, "data_table.exported")
    assert event.data == {"title": "Orders", "rows": 1} and event.organisation_id == MINE


def test_text_is_never_left_as_a_formula(client, world):
    for text in ("=1+1", "+1", "-1", "@SUM(A1)", ' =HYPERLINK("x")', "plain"):
        assert add(client, ORDERS, {"code": text}).status_code == 201
    content = client.get(f"/data-tables/{ORDERS}/export", headers=ADMIN).content
    cells = [line[1] for line in load_workbook(io.BytesIO(content))["data"].iter_rows(min_row=3)]
    assert {c.data_type for c in cells} == {"s"}
    assert [bool(c.quotePrefix) for c in cells] == [True] * 5 + [False]


def test_an_export_can_be_imported_again(client, world):
    data = {"code": "=x", "supplier": 2, "amount": 0.1, "paid": False, "due": "0999-01-31",
            "at": "2026-01-31T14:00:00.123456Z"}
    new = add(client, ORDERS, data).json()["id"]
    content = client.get(f"/data-tables/{ORDERS}/export", headers=ADMIN).content
    res = upload(client, ORDERS, content, key_column="id", commit="true")
    assert problems(res) == [] and res.json()["unchanged"] == 2
    assert world.rows[new].data == data


def test_a_table_too_large_to_export(client, db, world, monkeypatch):
    monkeypatch.setattr(spreadsheets, "EXPORT_MAX_ROWS", 0)
    res = client.get(f"/data-tables/{ORDERS}/export", headers=ADMIN)
    assert refusal(res) == (422, "data_tables.export_too_many") and not logged(db, "data_table.exported")


# --- the queries ---------------------------------------------------------------------

TABLE = DataTable(id=1, organisation_id=MINE, name="T", definition={})


class Queries(Recorder):
    def add(self, row):
        pass

    flush = add_all = lambda self, *_: None


@pytest.mark.parametrize("run", [
    lambda db: repository.get_tables(db, [1, 2], MINE),
    lambda db: repository.linking_columns(db, 1, MINE),
    lambda db: repository.add_version(db, TABLE, 1),
    lambda db: repository.list_versions(db, 1, MINE, limit=5, offset=0),
    lambda db: repository.get_row(db, 1, 1, MINE, delete=True),
    lambda db: repository.rows_with(db, 1, MINE, "code", ["a", "b"], lock=True),
    lambda db: repository.rows_with(db, 1, MINE, "id", [1], lock=True),
    lambda db: repository.existing_rows(db, 1, MINE, [1], hold=True),
    lambda db: repository.is_linked(db, 5, {2: ["a", "b"], 3: ["c"]}, MINE),
    lambda db: repository.texts_of(db, 1, MINE, [1], "name", limit=200),
    lambda db: repository.rows_after(db, 1, MINE, after=0, limit=5),
])
def test_every_query_is_for_one_organisation(run):
    db = Queries()
    run(db)
    assert db.sent
    for sql, params in zip(db.sent, db.params):
        [name] = re.findall(r"data_table(?:s|_rows|_versions)\.organisation_id = %\((\w+)\)s", sql.split("WHERE", 1)[1])
        assert params[name] == MINE


def test_changing_and_linking_get_along_and_deleting_gets_along_with_neither():
    db = Queries()
    repository.get_row(db, 1, 1, MINE, lock=True)
    repository.rows_with(db, 1, MINE, "code", ["a"], lock=True)
    repository.existing_rows(db, 1, MINE, [2, 1], hold=True)
    repository.get_row(db, 1, 1, MINE, delete=True)
    repository.existing_rows(db, 1, MINE, [1], hold=False)
    assert [sql.rsplit("FOR ", 1)[1] if "FOR " in sql else None for sql in db.sent] == [
        "NO KEY UPDATE", "NO KEY UPDATE", "KEY SHARE", "UPDATE", None]
    assert "ORDER BY data_table_rows.id FOR" in db.sent[1].replace("\n", "") .replace("  ", " ")
    assert "ORDER BY data_table_rows.id FOR" in db.sent[2].replace("\n", "").replace("  ", " ")


def test_looking_for_links_stays_in_the_tables_that_have_them():
    db = Queries()
    repository.is_linked(db, 5, {2: ["zza", "zzb"], 3: ["zzc"]}, MINE)
    [sql], [params] = db.sent, db.params
    assert sql.count("data_table_rows.table_id = ") == 2 and sql.count("data_table_rows.data @>") == 3
    assert "data_table_rows.id != " in sql and "zz" not in sql
    assert {2, 3} <= {v for v in params.values() if isinstance(v, int)}
    # nothing links here: no need to ask
    assert repository.is_linked(Queries(), 5, {}, MINE) is False


def test_columns_that_link_to_a_table_are_found_by_their_target():
    definition = {"columns": [{"key": "a", "type": "link", "table_id": 1}, {"key": "b", "type": "link", "table_id": 2},
                              {"key": "c", "type": "text"}]}

    class One(Recorder):
        def __iter__(self):
            return iter([(9, definition)])

    db = One()
    assert repository.linking_columns(db, 1, MINE) == {9: ["a"]}
    assert {"columns": [{"type": "link", "table_id": 1}]} in db.params[0].values()


# --- the migration -------------------------------------------------------------------

BEFORE, VERSIONS = "0b1c2d3e4f5a", "1c2d3e4f5a6b"


def test_the_migration_makes_the_table_the_model_describes():
    sql = render("upgrade", BEFORE, VERSIONS)
    [body] = re.findall(r"CREATE TABLE data_table_versions \((.*?)\n\);", sql, re.S)
    found = re.findall(r"^\s+(\w+) (?:SERIAL|INTEGER|JSONB|TIMESTAMP)(.*?),?\s*$", body, re.M)
    assert {name: "NOT NULL" not in rest for name, rest in found} == {
        c.name: c.nullable for c in DataTableVersion.__table__.c}
    assert ("FOREIGN KEY(table_id, organisation_id) REFERENCES data_tables (id, organisation_id) "
            "ON DELETE CASCADE") in body
    assert "UNIQUE (table_id, number)" in body


def test_versions_are_only_read_and_added_and_start_at_one():
    up, down = render("upgrade", BEFORE, VERSIONS), render("downgrade", VERSIONS, BEFORE)
    assert "GRANT SELECT, INSERT ON public.data_table_versions TO cx_app;" in up
    assert "CREATE POLICY cx_organisation ON public.data_table_versions TO cx_app USING (data_table_versions.organisation_id" in up
    assert "SELECT organisation_id, id, 1, definition, updated_at FROM data_tables" in up
    for sql, step in ((up, "CREATE TABLE"), (down, "DROP TABLE data_table_versions")):
        assert sql.index("SET LOCAL lock_timeout") < sql.index(step)


def test_values_of_a_link():
    assert values.stored("link", 5) == values.from_text("link", "5") == 5
    for bad in ("", "05x", "-1", "1e3", " 1"):
        with pytest.raises(values.Invalid):
            values.from_text("link", bad)


def test_a_row_matches_itself_whatever_spaces_are_around_its_key(client, world):
    """Cells are read without them. What is stored keeps them."""
    for code in ("  Spaced\u00a0", "Other "):
        assert add(client, ORDERS, {"code": code, "amount": 1}).status_code == 201
    exported = client.get(f"/data-tables/{ORDERS}/export", headers=ADMIN).content
    res = upload(client, ORDERS, exported, key_column="code", commit="true")
    assert problems(res) == [] and [res.json()[k] for k in ("created", "updated")] == [0, 0]
    res = upload(client, ORDERS, book(["code", "amount"], ["Spaced", 9]), key_column="code", commit="true")
    assert [res.json()[k] for k in ("created", "updated")] == [0, 1]
    assert {"code": "  Spaced\u00a0", "amount": 9} in [r.data for r in world.rows.values()]
    assert set(repository.SPACES) == {c for c in map(chr, range(1, 0x110000)) if c.isspace()}


def test_a_table_without_a_version_keeps_what_it_was(client, world):
    """One that an older API made while this was deployed."""
    world.versions.clear()
    before = copy.deepcopy(world.tables[SUPPLIERS].definition)
    change(client, SUPPLIERS, [*SUPPLIER_COLUMNS, {"key": "more", "type": "text"}])
    assert [(definition, by) for _, definition, by in world.versions] == [
        (before, None), (world.tables[SUPPLIERS].definition, 1)]


def test_the_longest_answer_fits_a_cell_and_comes_back(client, world):
    from modules.forms.dto import MAX_LONG_TEXT_LENGTH

    assert values.MAX_TEXT == MAX_LONG_TEXT_LENGTH < 32_767
    long = "ض" * values.MAX_TEXT
    assert add(client, ORDERS, {"code": long}).status_code == 201
    content = client.get(f"/data-tables/{ORDERS}/export", headers=ADMIN).content
    assert load_workbook(io.BytesIO(content))["data"].cell(3, 2).value == long
