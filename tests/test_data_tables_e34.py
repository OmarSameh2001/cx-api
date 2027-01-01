"""T3.4.5: data tables, their rows, who may reach them, what a row may hold,
filters, schema changes and the migration's SQL."""

import copy
import json
import re
from datetime import datetime, timezone

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

from modules.audit.model import AuditEvent
from modules.data_tables import repository, service, values
from modules.data_tables.model import DataTable, DataTableRow
from modules.organisations import repository as organisations_repository
from modules.roles import repository as roles_repository
from modules.roles.permissions import DEFAULT_ROLES, PermissionKey
from modules.workflows import repository as workflows_repository
from tests.conftest import employee_token
from tests.test_rls import render

MINE, OTHER = 10, 20
READER, WRITER, OUTSIDER, THEIRS = 5, 6, 7, 8
ALL = ["data_tables:read", "data_tables:update", "data_tables:delete"]
ADMIN = employee_token(id=1, organisation_id=MINE, permissions=ALL)
OTHER_ADMIN = employee_token(id=9, organisation_id=OTHER, permissions=ALL)
NOW = datetime(2026, 12, 24, tzinfo=timezone.utc)

DEFINITION = {
    "schema": "table/1.0",
    "columns": [
        {"key": "name", "type": "text", "required": True},
        {"key": "amount", "type": "number"},
        {"key": "open", "type": "boolean"},
        {"key": "due", "type": "date"},
        {"key": "at", "type": "datetime"},
    ],
    "access": {"read": [READER], "write": [WRITER]},
}


def user(role_id, *permissions, organisation_id=MINE):
    return employee_token(id=2, organisation_id=organisation_id, role_id=role_id,
                          permissions=list(permissions or ["data_tables:read"]))


class Store:
    """The two tables in memory, with the repository's own scoping."""

    def __init__(self):
        self.tables, self.rows, self.calls, self.listed = {}, {}, [], []
        self.versions, self.forgotten = [], []

    def lock_table(self, db, table_id, organisation_id, *, shared=False):
        self.calls.append(("lock", organisation_id, shared))

    def get_table(self, db, table_id, organisation_id):
        self.calls.append(("load", organisation_id))
        row = self.tables.get(table_id)
        return row if row is not None and row.organisation_id == organisation_id else None

    def get_by_name(self, db, organisation_id, name):
        return next((t for t in self.tables.values()
                     if t.organisation_id == organisation_id and t.name.lower() == name.lower()), None)

    def list_tables(self, db, organisation_id, *, role_id=None, everything=False, q=None, limit=50, offset=0):
        self.listed.append((organisation_id, role_id, everything))
        found = [t for t in self.tables.values() if t.organisation_id == organisation_id and (
            everything or role_id in [*t.definition["access"]["read"], *t.definition["access"]["write"]])]
        return found, len(found)

    def add(self, db, row):
        into = self.tables if isinstance(row, DataTable) else self.rows
        row.id = len(into) + 1
        row.created_at = row.updated_at = NOW
        into[row.id] = row
        return row

    def delete(self, db, row):
        (self.tables if isinstance(row, DataTable) else self.rows).pop(row.id)

    def list_versions(self, db, table_id, organisation_id, *, limit, offset):
        found = [v for v in self.versions if v[0] == table_id]
        return found[:limit], len(found)

    def add_version(self, db, table, changed_by, *, since=None):
        self.versions.append((table.id, copy.deepcopy(table.definition), changed_by))
        return sum(v[0] == table.id for v in self.versions)

    def linking_columns(self, db, table_id, organisation_id):
        links = {t.id: [c["key"] for c in t.definition["columns"] if c.get("table_id") == table_id]
                 for t in self.tables.values() if t.organisation_id == organisation_id}
        return {t: keys for t, keys in links.items() if keys}

    def is_linked(self, db, row_id, links, organisation_id):
        return any(r.data.get(key) == row_id for t, keys in links.items() for key in keys
                   for r in self._of(t, organisation_id) if r.id != row_id)

    def get_row(self, db, table_id, row_id, organisation_id, *, lock=False, delete=False):
        self.calls.append(("row", organisation_id, "delete" if delete else lock))
        row = self.rows.get(row_id)
        ours = row is not None and (row.table_id, row.organisation_id) == (table_id, organisation_id)
        return row if ours else None

    def _of(self, table_id, organisation_id):
        return [r for r in self.rows.values() if (r.table_id, r.organisation_id) == (table_id, organisation_id)]

    def count_rows(self, db, table_id, organisation_id):
        return len(self._of(table_id, organisation_id))

    def any_row(self, db, table_id, organisation_id, key, *, with_value):
        return any((key in r.data) == with_value for r in self._of(table_id, organisation_id))

    def forget_sources(self, db, organisation_id, row_ids, columns):
        self.forgotten.append((organisation_id, list(row_ids), set(columns)))

    def list_rows(self, db, table_id, organisation_id, **asked):
        self.listed.append((table_id, organisation_id, asked))
        rows = self._of(table_id, organisation_id)
        return rows, len(rows)


@pytest.fixture
def store(monkeypatch):
    store = Store()
    for name in ("lock_table", "get_table", "get_by_name", "list_tables", "add", "delete", "get_row",
                 "count_rows", "any_row", "list_rows", "add_version", "linking_columns", "is_linked",
                 "forget_sources", "list_versions"):
        monkeypatch.setattr(repository, name, getattr(store, name))
    monkeypatch.setattr(workflows_repository, "versions_in_use", lambda db, organisation_id: [])
    roles = {MINE: {READER, WRITER, OUTSIDER}, OTHER: {THEIRS}}
    monkeypatch.setattr(roles_repository, "ids_in_organisation",
                        lambda db, ids, organisation_id: set(ids) & roles[organisation_id])
    return store


@pytest.fixture
def made(client, store):
    res = client.post("/data-tables", headers=ADMIN, json={"name": "Stock", "definition": DEFINITION})
    assert res.status_code == 201, res.text
    return res.json()


@pytest.fixture
def row(client, made):
    res = client.post("/data-tables/1/rows", headers=ADMIN, json={"data": {"name": "Secret bolt", "amount": 4}})
    assert res.status_code == 201, res.text
    return res.json()


def logged(db, action):
    return [e for e in db.added if isinstance(e, AuditEvent) and e.action == action]


def columns(*changed, drop=(), add=()):
    definition = copy.deepcopy(DEFINITION)
    definition["columns"] = [c for c in definition["columns"] if c["key"] not in drop]
    for key, change in changed:
        next(c for c in definition["columns"] if c["key"] == key).update(change)
    definition["columns"] += list(add)
    return definition


def change(client, body, table, headers=ADMIN):
    return client.patch("/data-tables/1", headers={**headers, "If-Match": table["etag"]}, json=body)


# --- isolation ---------------------------------------------------------------------

ROW = {"data": {"name": "x"}}
ROUTES = [
    ("GET", "/data-tables", None),
    ("POST", "/data-tables", {"name": "New", "definition": DEFINITION}),
    ("GET", "/data-tables/1", None),
    ("PATCH", "/data-tables/1", {"name": "Taken"}),
    ("DELETE", "/data-tables/1", None),
    ("GET", "/data-tables/1/rows", None),
    ("POST", "/data-tables/1/rows", ROW),
    ("GET", "/data-tables/1/rows/1", None),
    ("PATCH", "/data-tables/1/rows/1", ROW),
    ("DELETE", "/data-tables/1/rows/1", None),
]
OF_A_TABLE = [r for r in ROUTES if "/1" in r[1]]
# tested in test_data_tables_e43.py
LATER = {
    ("GET", "/data-tables/{table_id}/versions"), ("GET", "/data-tables/{table_id}/usage"),
    ("GET", "/data-tables/{table_id}/import/template"), ("POST", "/data-tables/{table_id}/import"),
    ("GET", "/data-tables/{table_id}/export"),
}


def test_these_are_all_the_routes():
    import main

    paths = {(m, r.path) for r in main.app.routes if r.path.startswith("/data-tables") for m in r.methods}
    assert paths == {(m, p.replace("/rows/1", "/rows/{row_id}").replace("/1", "/{table_id}")) for m, p, _ in ROUTES} | LATER


@pytest.mark.parametrize("method, path, body", ROUTES)
def test_each_route_needs_a_data_table_permission(client, store, method, path, body):
    nobody = employee_token(organisation_id=MINE, role_id=WRITER, permissions=["forms:read", "workflows:update"])
    assert client.request(method, path, headers=nobody, json=body).status_code == 403
    assert client.request(method, path, json=body).status_code == 401
    assert store.calls == [] and store.tables == {}


@pytest.mark.parametrize("method, path, body", OF_A_TABLE)
def test_another_organisation_s_table_is_not_there(client, db, store, made, row, method, path, body):
    before = (made["name"], copy.deepcopy(store.rows[1].data), db.commits)
    store.calls.clear()
    store.listed.clear()
    res = client.request(method, path, headers={**OTHER_ADMIN, "If-Match": made["etag"]}, json=body)
    missing = client.request(method, path.replace("/1", "/999", 1), headers={**OTHER_ADMIN, "If-Match": "x"}, json=body)
    assert res.status_code == missing.status_code == 404
    assert res.json() == missing.json() and res.json()["error"] == "data_tables.not_found"
    assert (store.tables[1].name, store.rows[1].data, db.commits) == before
    assert len(store.rows) == 1 and store.listed == []
    assert {c[1] for c in store.calls} == {OTHER}


def test_a_row_is_only_reached_through_its_own_table(client, store, made, row):
    client.post("/data-tables", headers=ADMIN, json={"name": "Second", "definition": DEFINITION})
    for method, body in (("GET", None), ("PATCH", ROW), ("DELETE", None)):
        res = client.request(method, "/data-tables/2/rows/1", headers=ADMIN, json=body)
        assert (res.status_code, res.json()["error"]) == (404, "data_tables.row_not_found")
    assert store.rows[1].data == {"name": "Secret bolt", "amount": 4}


def test_lists_and_new_ones_are_the_caller_s_organisation_s(client, store, made):
    res = client.post("/data-tables", headers=OTHER_ADMIN, json={"name": "Stock", "definition": {
        **DEFINITION, "access": {}}})
    assert res.status_code == 201 and store.tables[2].organisation_id == OTHER
    assert [t["id"] for t in client.get("/data-tables", headers=ADMIN).json()["items"]] == [1]
    assert [t["id"] for t in client.get("/data-tables", headers=OTHER_ADMIN).json()["items"]] == [2]
    body = {"name": "Mine", "definition": DEFINITION, "organisation_id": OTHER}
    assert client.post("/data-tables", headers=ADMIN, json=body).status_code == 422


@pytest.mark.parametrize("ids", [[THEIRS], [999]])
def test_access_names_only_the_organisation_s_roles(client, store, made, ids):
    definition = {**DEFINITION, "access": {"read": ids}}
    for res in (client.post("/data-tables", headers=ADMIN, json={"name": "B", "definition": definition}),
                change(client, {"definition": definition}, made)):
        assert (res.status_code, res.json()["error"]) == (422, "data_tables.unknown_roles")
    assert len(store.tables) == 1 and store.tables[1].definition["access"]["read"] == [READER]


# --- who may do what ---------------------------------------------------------------

# who: (token, read status, write status) on a table that names READER and WRITER
WHO = {
    "manages": (user(None, "data_tables:update"), 200, 201),
    "reader": (user(READER), 200, 403),
    "writer": (user(WRITER), 200, 201),
    "other role": (user(OUTSIDER), 404, 404),
    "no role": (user(None), 404, 404),
    "may delete tables only": (user(WRITER, "data_tables:delete"), 403, 403),
}


@pytest.mark.parametrize("who", WHO)
def test_the_access_matrix(client, store, made, row, who):
    token, read, write = WHO[who]
    for path in ("/data-tables/1", "/data-tables/1/rows", "/data-tables/1/rows/1"):
        assert client.get(path, headers=token).status_code == read, path
    ok = {201: 200}.get(write, write)
    assert client.post("/data-tables/1/rows", headers=token, json=ROW).status_code == write
    assert client.patch("/data-tables/1/rows/1", headers=token, json=ROW).status_code == ok
    assert client.delete("/data-tables/1/rows/1", headers=token).status_code == {201: 204}.get(write, write)
    if write != 201:
        assert len(store.rows) == 1 and store.rows[1].data["name"] == "Secret bolt"
    listed = client.get("/data-tables", headers=token)
    if read == 403:
        assert listed.status_code == 403
    else:
        assert [t["can_write"] for t in listed.json()["items"]] == ([] if read == 404 else [write == 201])


def test_changing_and_deleting_a_table_have_their_own_permissions(client, store, made):
    for who in (user(WRITER), user(WRITER, "data_tables:read", "data_tables:delete")):
        assert client.patch("/data-tables/1", headers={**who, "If-Match": made["etag"]}, json={}).status_code == 403
        assert client.post("/data-tables", headers=who, json={"name": "x", "definition": DEFINITION}).status_code == 403
    assert client.delete("/data-tables/1", headers=user(None, "data_tables:update")).status_code == 403
    # may delete tables, but can't see this one
    hidden = user(OUTSIDER, "data_tables:read", "data_tables:delete")
    assert client.delete("/data-tables/1", headers=hidden).status_code == 404
    assert client.delete("/data-tables/1", headers=user(READER, "data_tables:read", "data_tables:delete")).status_code == 204
    assert store.tables == {}


def test_only_the_admin_role_starts_with_them():
    assert [a for r, a in PermissionKey.all_pairs() if r == "data_tables"] == ["read", "update", "delete"]
    for name, _, keys in DEFAULT_ROLES:
        assert keys is None if name == "admin" else all(r != "data_tables" for r, _ in keys)


# --- tables ------------------------------------------------------------------------


def test_names_are_unique_whatever_their_case(client, store, made):
    res = client.post("/data-tables", headers=ADMIN, json={"name": " STOCK ", "definition": DEFINITION})
    assert (res.status_code, res.json()["error"]) == (409, "data_tables.name_taken")
    assert change(client, {"name": "stock"}, made).status_code == 200


@pytest.mark.parametrize("definition", [
    {"columns": []},
    {"columns": [{"key": "a", "type": "text"}, {"key": "a", "type": "text"}]},
    {"columns": [{"key": "a b", "type": "text"}]},
    {"columns": [{"key": "a:b", "type": "text"}]},
    {"columns": [{"key": "a", "type": "money"}]},
    {"columns": [{"key": "id", "type": "number"}]},
])
def test_a_bad_definition_is_refused(client, store, definition):
    res = client.post("/data-tables", headers=ADMIN, json={"name": "Bad", "definition": definition})
    assert res.status_code == 422 and not store.tables


def test_a_change_needs_the_table_last_read(client, store, made):
    res = client.patch("/data-tables/1", headers=ADMIN, json={"name": "New"})
    assert (res.status_code, res.json()["error"]) == (428, "data_tables.if_match_required")
    assert change(client, {"name": "Tab one"}, made).status_code == 200
    res = change(client, {"name": "Tab two"}, made)
    assert (res.status_code, res.json()["error"]) == (409, "data_tables.changed")
    assert store.tables[1].name == "Tab one"


def test_the_table_is_locked_before_it_is_loaded(client, store, made, row):
    for method, path, body, shared in (
        ("PATCH", "/data-tables/1", {"name": "New"}, False), ("POST", "/data-tables/1/rows", ROW, True),
        ("PATCH", "/data-tables/1/rows/1", ROW, True), ("DELETE", "/data-tables/1/rows/1", None, True),
        ("DELETE", "/data-tables/1", None, False),
    ):
        store.calls.clear()
        client.request(method, path, headers={**ADMIN, "If-Match": "x"}, json=body)
        assert store.calls[:2] == [("lock", MINE, shared), ("load", MINE)], path


def test_a_role_deleted_since_does_not_block_other_changes(client, store, made, row, monkeypatch):
    # READER and WRITER are gone; only OUTSIDER still exists
    monkeypatch.setattr(roles_repository, "ids_in_organisation", lambda db, ids, organisation_id: set(ids) & {OUTSIDER})
    definition = {**DEFINITION, "access": {"read": [READER, OUTSIDER], "write": [WRITER]}}
    res = change(client, {"definition": definition}, made)
    assert res.status_code == 200, res.text
    # a new one still has to be the organisation's
    definition = {**DEFINITION, "access": {"read": [READER, THEIRS], "write": [WRITER]}}
    res = change(client, {"definition": definition}, res.json())
    assert (res.status_code, res.json()["error"]) == (422, "data_tables.unknown_roles")
    assert str(THEIRS) in res.json()["detail"] and str(READER) not in res.json()["detail"]
    # once taken out, the deleted one can't be named again
    res = change(client, {"definition": {**DEFINITION, "access": {"read": [OUTSIDER]}}},
                 client.get("/data-tables/1", headers=ADMIN).json())
    assert res.status_code == 200
    assert change(client, {"definition": definition}, res.json()).status_code == 422


def test_a_name_taken_at_the_same_moment_on_create(client, db, store, monkeypatch):
    def taken(*_):
        raise IntegrityError("insert", {}, Exception("uq_data_tables_organisation_name"))

    monkeypatch.setattr(repository, "add", taken)
    res = client.post("/data-tables", headers=ADMIN, json={"name": "Stock", "definition": DEFINITION})
    assert (res.status_code, res.json()["error"]) == (409, "data_tables.name_taken")
    assert (db.rollbacks, db.commits) == (1, 0)


def test_a_name_taken_at_the_same_moment_on_a_rename(client, db, store, made, monkeypatch):
    def taken():
        raise IntegrityError("update", {}, Exception("uq_data_tables_organisation_name"))

    monkeypatch.setattr(db, "commit", taken)
    res = change(client, {"name": "Parts"}, made)
    assert (res.status_code, res.json()["error"]) == (409, "data_tables.name_taken")
    assert db.rollbacks == 1


def test_audit_entries_of_a_wide_table_keep_their_row_and_title(client, db, store):
    keys = [f"c{i:03d}".ljust(40, "x") for i in range(100)]
    definition = {"columns": [{"key": k, "type": "number"} for k in keys]}
    title = "T" * 120
    made = client.post("/data-tables", headers=ADMIN, json={"name": title, "definition": definition}).json()
    values_ = {k: 1 for k in keys}
    assert client.post("/data-tables/1/rows", headers=ADMIN, json={"data": values_}).status_code == 201
    assert client.patch("/data-tables/1/rows/1", headers=ADMIN,
                        json={"data": {k: 2 for k in keys}}).status_code == 200
    assert client.delete("/data-tables/1/rows/1", headers=ADMIN).status_code == 204
    definition["columns"][0]["label"] = "First"
    assert change(client, {"definition": definition}, made).status_code == 200
    assert client.delete("/data-tables/1", headers=ADMIN).status_code == 204
    events = [e for e in db.added if isinstance(e, AuditEvent)]
    assert len(events) == 6
    for event in events:
        assert event.data["title"] == title and event.data["column_count"] == 100, event.action
        assert event.data["columns"] == keys[:service.LOGGED_COLUMNS], event.action
    assert [e.data.get("row_id") for e in events[1:4]] == [1, 1, 1]
    assert events[4].data["definition_changed"] is True and events[5].data["rows"] == 0


def test_data_tables_keep_an_organisation_from_counting_as_empty():
    class Counts:
        def execute(self, statement):
            self.sql = str(statement.compile(dialect=postgresql.dialect()))
            return self

        def one(self):
            return type("Row", (), {"_mapping": {}})

    db = Counts()
    organisations_repository.contents(db, MINE)
    assert re.search(r"FROM data_tables\s+WHERE data_tables\.organisation_id = ", db.sql)


# --- schema changes over rows ------------------------------------------------------


@pytest.mark.parametrize("definition, code, column", [
    (columns(drop=["amount"]), "column_in_use", "amount"),
    (columns(("amount", {"type": "text"})), "column_in_use", "amount"),
    (columns(("open", {"required": True})), "rows_lack_value", "open"),
    (columns(add=[{"key": "new", "type": "text", "required": True}]), "rows_lack_value", "new"),
])
def test_a_change_that_would_break_rows_is_refused(client, store, made, row, definition, code, column):
    res = change(client, {"definition": definition}, made)
    assert (res.status_code, res.json()["error"]) == (409, f"data_tables.{code}")
    assert column in res.json()["detail"]
    assert store.tables[1].definition == made["definition"]


@pytest.mark.parametrize("definition", [
    columns(drop=["open"]),
    columns(("open", {"type": "text"})),
    columns(("amount", {"required": True, "label": "Count"})),
    columns(add=[{"key": "new", "type": "text"}]),
])
def test_a_change_the_rows_allow(client, store, made, row, definition):
    assert change(client, {"definition": definition}, made).status_code == 200


def test_without_rows_anything_goes(client, store, made):
    definition = columns(("amount", {"type": "text", "required": True}), drop=["name"])
    assert change(client, {"definition": definition}, made).status_code == 200


# --- what a row may hold ------------------------------------------------------------


@pytest.mark.parametrize("data, stored", [
    ({"amount": 2.5, "open": False, "due": "2028-02-29"}, {"amount": 2.5, "open": False, "due": "2028-02-29"}),
    ({"amount": 0, "open": None, "due": ""}, {"amount": 0}),
    ({"at": "2026-01-31T14:00:00+03:00"}, {"at": "2026-01-31T11:00:00.000000Z"}),
    ({"at": "2026-01-31T14:00Z"}, {"at": "2026-01-31T14:00:00.000000Z"}),
])
def test_values_are_stored_by_type(client, store, made, data, stored):
    res = client.post("/data-tables/1/rows", headers=ADMIN, json={"data": {"name": "a", **data}})
    assert res.status_code == 201, res.text
    assert res.json()["data"] == store.rows[1].data == {"name": "a", **stored}


@pytest.mark.parametrize("data, code, column", [
    ({"name": 5}, "not_text", "name"),
    ({"name": "x" * (values.MAX_TEXT + 1)}, "text_too_long", "name"),
    ({"name": ""}, "value_required", "name"),
    ({}, "value_required", "name"),
    ({"amount": True}, "not_number", "amount"),
    ({"amount": "5"}, "not_number", "amount"),
    ({"amount": float("nan")}, "not_number", "amount"),
    ({"amount": float("inf")}, "not_number", "amount"),
    ({"amount": 10 ** 400}, "not_number", "amount"),
    ({"open": 1}, "not_boolean", "open"),
    ({"due": "2026-02-30"}, "not_date", "due"),
    ({"due": "20260101"}, "not_date", "due"),
    ({"at": "2026-01-31T14:00:00"}, "not_datetime", "at"),
    ({"at": "0001-01-01T00:00:00+05:00"}, "not_datetime", "at"),
    ({"ghost": 1}, "unknown_column", "ghost"),
])
def test_a_wrong_value_names_its_column(client, store, made, data, code, column):
    sent = {"data": data if not data or "name" in data else {"name": "a", **data}}
    # json.dumps, as httpx refuses NaN
    res = client.post("/data-tables/1/rows", headers={**ADMIN, "Content-Type": "application/json"},
                      content=json.dumps(sent))
    assert (res.status_code, res.json()["error"]) == (422, f"data_tables.{code}"), res.text
    assert column in res.json()["detail"] and not store.rows


def test_bad_characters_are_refused(client, store, made):
    res = client.post("/data-tables/1/rows", headers=ADMIN, json={"data": {"name": "a\u0000"}})
    assert res.status_code == 422 and not store.rows


def test_a_change_merges_and_locks_the_row(client, db, store, made, row):
    store.calls.clear()
    res = client.patch("/data-tables/1/rows/1", headers=user(WRITER), json={"data": {"open": True, "amount": None}})
    assert res.json()["data"] == {"name": "Secret bolt", "open": True}
    assert ("row", MINE, True) in store.calls and store.rows[1].updated_by == 2
    res = client.patch("/data-tables/1/rows/1", headers=ADMIN, json={"data": {"name": None}})
    assert res.json()["error"] == "data_tables.value_required"
    [event] = logged(db, "data_table.row_updated")
    assert event.data == {"title": "Stock", "row_id": 1, "columns": ["amount", "open"], "column_count": 2}
    # nothing changes, nothing is logged
    client.patch("/data-tables/1/rows/1", headers=ADMIN, json={"data": {"open": True}})
    assert len(logged(db, "data_table.row_updated")) == 1


def test_the_audit_log_has_no_values(client, db, store, made, row):
    client.patch("/data-tables/1/rows/1", headers=ADMIN, json={"data": {"name": "Secret nut"}})
    client.delete("/data-tables/1/rows/1", headers=ADMIN)
    assert change(client, {"definition": columns(drop=["open"])}, made).status_code == 200
    assert client.delete("/data-tables/1", headers=ADMIN).status_code == 204
    events = [e for e in db.added if isinstance(e, AuditEvent)]
    assert [e.action for e in events] == ["data_table.created", "data_table.row_created", "data_table.row_updated",
                                          "data_table.row_deleted", "data_table.updated", "data_table.deleted"]
    assert {(e.organisation_id, e.entity_type, e.entity_id) for e in events} == {(MINE, "data_table", 1)}
    assert "Secret" not in json.dumps([[e.data, e.changes] for e in events])
    assert events[-2].data["definition_changed"] and not events[-2].data["access_changed"]


# --- filters, sorting, paging ------------------------------------------------------


def test_filters_are_typed_by_their_column(client, store, made):
    res = client.get("/data-tables/1/rows", headers=ADMIN, params={"filter": [
        "name:contains:a:b", "amount:gte:2.5", "amount:eq:3", "open:ne:true", "due:empty", "due:empty:false",
        "at:lt:2026-01-31T14:00:00+02:00",
    ], "sort": "amount", "order": "desc", "limit": 100, "offset": 3})
    assert res.status_code == 200, res.text
    table_id, organisation_id, asked = store.listed[-1]
    assert (table_id, organisation_id, asked["sort"], asked["descending"], asked["limit"], asked["offset"]) == (
        1, MINE, ("amount", "number"), True, 100, 3)
    assert [(f.key, f.op, f.value) for f in asked["filters"]] == [
        ("name", "contains", "a:b"), ("amount", "gte", 2.5), ("amount", "eq", 3), ("open", "ne", True),
        ("due", "empty", True), ("due", "empty", False), ("at", "lt", "2026-01-31T12:00:00.000000Z"),
    ]


@pytest.mark.parametrize("bad", [
    "ghost:eq:1", "name", "name:like:a", "name:eq", "amount:contains:1", "open:lt:true", "amount:eq:nan",
    "amount:eq:1_000", "amount:eq:abc", "open:eq:yes", "due:eq:2026-13-01", "at:eq:2026-01-31", "due:empty:maybe",
    "name') OR 1=1 --:eq:x",
])
def test_a_bad_filter_is_refused(client, store, made, bad):
    res = client.get("/data-tables/1/rows", headers=ADMIN, params={"filter": bad})
    assert (res.status_code, res.json()["error"]) == (422, "data_tables.bad_filter"), res.text
    assert not store.listed


def test_bad_sorting_and_paging_are_refused(client, store, made):
    for query in ("sort=ghost", "order=up", "limit=101", "limit=0", "offset=-1", "filter=name:eq:%00",
                  "&".join(["filter=name:eq:a"] * 21)):
        assert client.get(f"/data-tables/1/rows?{query}", headers=ADMIN).status_code == 422, query
    assert not store.listed


# --- the queries --------------------------------------------------------------------


class Recorder:
    """Keeps the SQL a repository function sends, and its parameters."""

    def __init__(self):
        self.sent, self.params = [], []

    def execute(self, statement):
        compiled = statement.compile(dialect=postgresql.dialect())
        self.sent.append(str(compiled))
        self.params.append(compiled.params)
        return self

    scalars = execute

    def scalar(self, statement):
        self.execute(statement)

    def scalar_one_or_none(self):
        return None

    def __iter__(self):
        return iter([])


@pytest.mark.parametrize("call", [
    lambda db: repository.lock_table(db, 1, MINE),
    lambda db: repository.get_table(db, 1, MINE),
    lambda db: repository.get_by_name(db, MINE, "Stock"),
    lambda db: repository.list_tables(db, MINE, role_id=READER, q="50%"),
    lambda db: repository.list_tables(db, MINE, everything=True),
    lambda db: repository.get_row(db, 1, 1, MINE, lock=True),
    lambda db: repository.count_rows(db, 1, MINE),
    lambda db: repository.any_row(db, 1, MINE, "amount", with_value=False),
    lambda db: repository.list_rows(db, 1, MINE, filters=[], sort=("amount", "number")),
])
def test_every_query_is_for_one_organisation(call):
    db = Recorder()
    call(db)
    assert db.sent
    for sql, params in zip(db.sent, db.params):
        [name] = re.findall(r"data_table(?:s|_rows)\.organisation_id = %\((\w+)\)s", sql.split("WHERE", 1)[1])
        assert params[name] == MINE


def test_a_writer_of_rows_shares_the_table_s_lock():
    db = Recorder()
    repository.lock_table(db, 1, MINE, shared=True)
    repository.lock_table(db, 1, MINE)
    assert db.sent[0].endswith("FOR SHARE") and db.sent[1].endswith("FOR UPDATE")


def test_a_list_without_update_shows_only_what_the_role_may_read():
    db = Recorder()
    assert repository.list_tables(db, MINE, role_id=None) == ([], 0) and db.sent == []
    repository.list_tables(db, MINE, role_id=READER)
    assert db.sent[0].count("data_tables.definition @>") == 2


def test_column_keys_and_values_are_only_ever_parameters():
    db = Recorder()
    filters = [repository.Filter(*f) for f in (
        ("zzkey", "text", "contains", "50%_zzvalue"), ("zzkey", "text", "eq", "zzvalue"),
        ("zzkey", "number", "gt", 3), ("zzkey", "date", "lte", "2026-01-01"), ("zzkey", "boolean", "empty", True),
    )]
    repository.list_rows(db, 1, MINE, filters=filters, sort=("zzkey", "datetime"), descending=True)
    sql = db.sent[-1]
    assert "zzkey" not in sql and "zzvalue" not in sql
    # eq is JSONB containment
    assert "data_table_rows.data @>" in sql and {"zzkey": "zzvalue"} in db.params[-1].values()
    # LIKE's own characters in the value are escaped
    assert "ESCAPE '/'" in sql and "50/%/_zzvalue" in db.params[-1].values()
    assert 'COLLATE "C"' in sql and "jsonb_typeof" in sql and "DESC NULLS LAST" in sql


# --- the migration ------------------------------------------------------------------

BEFORE, TABLES = "1e2f3a4b5c6d", "2f3a4b5c6d7e"


def test_the_migration_makes_the_tables_the_models_describe():
    sql = render("upgrade", BEFORE, TABLES)
    for model in (DataTable, DataTableRow):
        [body] = re.findall(rf"CREATE TABLE {model.__tablename__} \((.*?)\n\);", sql, re.S)
        found = re.findall(r"^\s+(\w+) (?:SERIAL|INTEGER|VARCHAR|TEXT|JSONB|TIMESTAMP)(.*?),?\s*$", body, re.M)
        assert {name: "NOT NULL" not in rest for name, rest in found} == {c.name: c.nullable for c in model.__table__.c}
    assert ("FOREIGN KEY(table_id, organisation_id) REFERENCES data_tables (id, organisation_id) "
            "ON DELETE CASCADE") in sql
    assert "CREATE UNIQUE INDEX uq_data_tables_organisation_name ON data_tables (organisation_id, lower(name));" in sql
    assert "CREATE INDEX ix_data_table_rows_table ON data_table_rows (table_id, id);" in sql


def test_the_migration_protects_both_and_grants_the_admin_roles():
    up, down = render("upgrade", BEFORE, TABLES), render("downgrade", TABLES, BEFORE)
    assert up.index("SET LOCAL lock_timeout") < up.index("CREATE TABLE data_tables")
    policies = dict(re.findall(r"CREATE POLICY cx_organisation ON public\.(\w+) TO cx_app USING \((.*?)\) WITH CHECK", up))
    assert set(policies) == {"data_tables", "data_table_rows"}
    assert all(own.startswith(f"{table}.organisation_id = ") for table, own in policies.items())
    assert re.findall(r"SELECT 'data_tables', '(\w+)'", up) == ["read", "update", "delete"]
    assert "WHERE r.is_system" in up
    steps = ["SET LOCAL lock_timeout", "DELETE FROM role_permissions", "DELETE FROM permissions",
             "DROP TABLE data_table_rows", "DROP TABLE data_tables"]
    places = [down.index(s) for s in steps]
    assert places == sorted(places)
