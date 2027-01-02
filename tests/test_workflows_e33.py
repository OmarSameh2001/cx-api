"""E3.3: workflow drafts, publishing and retiring, who may do each, and the
migration's SQL. What the checks look for is in test_workflow_checks_e33.py;
here they are stubbed."""

import copy
import json
import re
from datetime import datetime, timezone

import pytest
from sqlalchemy import inspect
from sqlalchemy.dialects import postgresql

from modules.audit.model import AuditEvent
from modules.employees import repository as employees_repo
from modules.events.model import OutboxEvent
from modules.roles.permissions import DEFAULT_ROLES, PermissionKey
from modules.workflows import checks, repository, service
from modules.workflows.checks import Issue
from modules.workflows.document import WorkflowDocument
from modules.workflows.model import Workflow, WorkflowVersion
from tests.conftest import employee_token
from tests.test_rls import render

MINE, OTHER = 10, 20
ALL = ["workflows:read", "workflows:update", "workflows:publish"]
ADMIN = employee_token(id=1, organisation_id=MINE, permissions=ALL)
OTHER_ADMIN = employee_token(id=9, organisation_id=OTHER, permissions=ALL)
NOW = datetime(2026, 12, 24, tzinfo=timezone.utc)

LEAVE = {
    "schema": "workflow/1.0",
    "nodes": [
        {"id": "start", "type": "trigger", "config": {"form_id": 7, "filter": {"==": [{"var": "q.days"}, 1]}}},
        {"id": "boss", "type": "approval", "config": {"approvers": [{"kind": "manager"}, {"kind": "role", "role_id": 3}]}},
        {"id": "done", "type": "end"},
    ],
    "edges": [
        {"id": "e1", "source": "start", "target": "boss"},
        {"id": "e2", "source": "boss", "port": "approved", "target": "done"},
        {"id": "e3", "source": "boss", "port": "rejected", "target": "done"},
    ],
}


class Store:
    """The two tables in memory, with the repository's own scoping."""

    def __init__(self):
        self.rows, self.versions, self.calls = {}, [], []

    def lock_workflow(self, db, workflow_id, organisation_id):
        self.calls.append(("lock", workflow_id, organisation_id))

    def get_workflow(self, db, workflow_id, organisation_id):
        self.calls.append(("load", workflow_id, organisation_id))
        row = self.rows.get(workflow_id)
        return row if row is not None and row.organisation_id == organisation_id else None

    def list_workflows(self, db, organisation_id, *, status=None, q=None, limit=50, offset=0):
        self.calls.append(("list", organisation_id, status, q))
        rows = [r for r in self.rows.values() if r.organisation_id == organisation_id]
        return rows[offset:offset + limit], len(rows)

    def add_workflow(self, db, workflow):
        workflow.id = len(self.rows) + 1
        workflow.created_at = workflow.updated_at = NOW
        self.rows[workflow.id] = workflow
        return workflow

    def add_version(self, db, workflow, *, document, published_by):
        number = 1 + sum(v.workflow_id == workflow.id for v in self.versions)
        version = WorkflowVersion(id=workflow.id * 100 + number, workflow_id=workflow.id, number=number,
                                  document=copy.deepcopy(document), published_by=published_by, published_at=NOW)
        self.versions.append(version)
        workflow.current_version, workflow.current_version_id = version, version.id
        return version

    def list_versions(self, db, workflow_id, organisation_id):
        self.calls.append(("versions", workflow_id, organisation_id))
        return [v for v in reversed(self.versions) if v.workflow_id == workflow_id]

    def get_version(self, db, workflow_id, number, organisation_id):
        self.calls.append(("version", workflow_id, organisation_id))
        return next((v for v in self.versions if (v.workflow_id, v.number) == (workflow_id, number)), None)


@pytest.fixture
def store(monkeypatch):
    store = Store()
    for name in ("lock_workflow", "get_workflow", "list_workflows", "add_workflow", "add_version", "list_versions",
                 "get_version"):
        monkeypatch.setattr(repository, name, getattr(store, name))
    # who published a version (E3.7)
    people = {(MINE, 1): "Ada Admin"}
    monkeypatch.setattr(employees_repo, "names_in_organisation", lambda db, ids, organisation_id: {
        i: people[organisation_id, i] for i in ids if (organisation_id, i) in people
    })
    return store


@pytest.fixture
def issues(monkeypatch):
    """What the checks find, and what they were asked."""
    found, asked = [], []

    def check(db, document, *, organisation_id, workflow_id, publisher=None, shared=None):
        # only what runs already is checked for nobody
        assert publisher is None or publisher.organisation_id == organisation_id
        asked.append((document, organisation_id, workflow_id))
        return list(found)

    monkeypatch.setattr(checks, "check", check)
    found_and_asked = type("Checks", (), {"found": found, "asked": asked})
    return found_and_asked


@pytest.fixture
def made(client, store, issues):
    """A saved draft: its body as the API returned it."""
    res = client.post("/workflows", headers=ADMIN, json={"name": "Leave", "document": LEAVE})
    assert res.status_code == 201, res.text
    return res.json()


def match(body, headers=ADMIN, **more):
    return {**headers, "If-Match": body["draft_etag"], **more}


def publish(client, body, headers=ADMIN):
    return client.post(f"/workflows/{body['id']}/publish", headers=match(body, headers))


def logged(db, action):
    return [e for e in db.added if isinstance(e, AuditEvent) and e.action == action]


# --- who may do what ---------------------------------------------------------------

DOCUMENT = {"document": LEAVE}
ROUTES = [
    ("GET", "/workflows", "read", None),
    ("POST", "/workflows", "update", {"name": "Leave"}),
    ("GET", "/workflows/node-types", "read", None),
    ("GET", "/workflows/templates", "read", None),
    ("GET", "/workflows/form-fields/7", "read", None),
    ("GET", "/workflows/affected-by-form/7", "read", None),
    ("GET", "/workflows/1", "read", None),
    ("GET", "/workflows/1/references", "read", None),
    ("GET", "/workflows/1/inputs", "read", None),
    ("PATCH", "/workflows/1", "update", {"name": "Taken"}),
    ("POST", "/workflows/1/check", "read", None),
    ("POST", "/workflows/1/simulate", "update", {}),
    ("POST", "/workflows/1/publish", "publish", None),
    ("POST", "/workflows/1/retire", "publish", None),
    ("GET", "/workflows/1/versions", "read", None),
    ("GET", "/workflows/1/versions/1", "read", None),
]


def test_these_are_all_the_routes():
    import main

    paths = {(m, r.path) for r in main.app.routes if r.path.startswith("/workflows") for m in r.methods}
    assert paths == {(m, p.replace("/1/versions/1", "/{workflow_id}/versions/{number}").replace("/1", "/{workflow_id}")
                      .replace("/7", "/{form_id}"))
                     for m, p, _, _ in ROUTES}


@pytest.mark.parametrize("method, path, action, body", ROUTES)
def test_each_route_needs_its_own_permission(client, store, method, path, action, body):
    others = [p for p in ALL if p != f"workflows:{action}"]
    res = client.request(method, path, headers=employee_token(organisation_id=MINE, permissions=others), json=body)
    assert res.status_code == 403
    assert store.calls == [] and store.rows == {}
    assert client.request(method, path, json=body).status_code == 401


@pytest.mark.parametrize("method, path, action, body", [r for r in ROUTES if "/1" in r[1]])
def test_another_organisation_s_workflow_is_not_there(client, db, store, made, method, path, action, body):
    assert publish(client, made).status_code == 200
    row, before = store.rows[1], copy.deepcopy(store.rows[1].draft)
    store.calls.clear()
    # with the right fingerprint too, which they could only have guessed
    res = client.request(method, path, headers=match(client.get("/workflows/1", headers=ADMIN).json(), OTHER_ADMIN),
                         json=body)
    missing = client.request(method, path.replace("/1", "/999", 1), headers={**OTHER_ADMIN, "If-Match": "x"}, json=body)
    assert res.status_code == missing.status_code == 404
    assert res.json() == missing.json() and res.json()["error"] == "workflows.not_found"
    assert (row.name, row.status, row.draft, len(store.versions)) == ("Leave", "live", before, 1)
    # every lookup was for the caller's own organisation
    assert {c[2] for c in store.calls[1:]} == {OTHER}


def test_lists_and_new_ones_are_the_caller_s_organisation_s(client, store, made):
    theirs = client.post("/workflows", headers=OTHER_ADMIN, json={"name": "Theirs"}).json()
    assert store.rows[theirs["id"]].organisation_id == OTHER
    assert [w["name"] for w in client.get("/workflows", headers=ADMIN).json()["items"]] == ["Leave"]
    assert [w["name"] for w in client.get("/workflows", headers=OTHER_ADMIN).json()["items"]] == ["Theirs"]
    # never taken from the client
    res = client.post("/workflows", headers=ADMIN, json={"name": "Mine", "organisation_id": OTHER})
    assert res.status_code == 422


def test_only_the_admin_role_starts_with_them():
    assert [a for r, a in PermissionKey.all_pairs() if r == "workflows"] == ["read", "update", "publish"]
    for name, _, keys in DEFAULT_ROLES:
        assert keys is None if name == "admin" else all(r != "workflows" for r, _ in keys)


# --- drafts ------------------------------------------------------------------------


def test_a_new_workflow_is_a_draft_with_every_default_filled_in(client, db, store, made):
    assert (made["status"], made["version"], made["has_unpublished_changes"]) == ("draft", None, True)
    assert made["document"] == WorkflowDocument.model_validate(LEAVE).to_json() == store.rows[1].draft
    assert made["created_by"] == 1 and len(made["draft_etag"]) == 24
    [event] = logged(db, "workflow.created")
    assert (event.organisation_id, event.entity_type, event.entity_id) == (MINE, "workflow", 1)
    assert event.data == {"title": "Leave", "nodes": 3}
    assert "approvers" not in json.dumps([event.changes, event.data])


def test_one_can_start_empty(client, store):
    body = client.post("/workflows", headers=ADMIN, json={"name": "  Empty  ", "description": " "}).json()
    assert body["document"] == {"schema": "workflow/1.0", "nodes": [], "edges": []}
    assert (body["name"], body["description"]) == ("Empty", None)


def test_the_list_has_no_documents(client, store, made):
    publish(client, made)
    body = client.get("/workflows?status=live&q=lea&limit=5", headers=ADMIN).json()
    assert (body["total"], body["limit"], body["offset"]) == (1, 5, 0)
    assert body["items"][0]["version"] == 1 and "document" not in body["items"][0]
    assert store.calls[-1] == ("list", MINE, "live", "lea")
    for bad in ("status=gone", "limit=0", "limit=201", "offset=-1", "q=%00"):
        assert client.get(f"/workflows?{bad}", headers=ADMIN).status_code == 422, bad


def test_a_save_changes_only_what_is_sent(client, db, store, made):
    res = client.patch("/workflows/1", headers=match(made), json={"description": "Up to 3 days"})
    body = res.json()
    assert res.status_code == 200 and body["draft_etag"] != made["draft_etag"]
    assert (body["name"], body["description"], body["document"]) == ("Leave", "Up to 3 days", made["document"])
    [event] = logged(db, "workflow.updated")
    assert event.changes == {"description": [None, "Up to 3 days"]}
    assert event.data == {"title": "Leave", "nodes": 3, "document_changed": False}
    body = client.patch("/workflows/1", headers=match(body), json={"description": None}).json()
    assert body["description"] is None


def test_a_changed_document_is_logged_without_its_content(client, db, store, made):
    shorter = {**LEAVE, "nodes": LEAVE["nodes"][:1], "edges": []}
    assert client.patch("/workflows/1", headers=match(made), json={"document": shorter}).status_code == 200
    [event] = logged(db, "workflow.updated")
    assert event.changes is None
    assert event.data == {"title": "Leave", "nodes": 1, "document_changed": True}


def test_a_save_that_changes_nothing_is_not_logged(client, db, store, made):
    body = client.patch("/workflows/1", headers=match(made), json={"name": "Leave", "document": made["document"]}).json()
    assert body["draft_etag"] == made["draft_etag"]
    assert logged(db, "workflow.updated") == []


def test_one_and_true_are_different_in_a_rule(client, store, made):
    made = publish(client, made).json()
    row = store.rows[1]
    inspect(row)._commit_all(row.__dict__)  # as if just loaded
    changed = copy.deepcopy(made["document"])
    changed["nodes"][0]["config"]["filter"]["=="][1] = True
    assert changed == row.draft  # to Python, and so to SQLAlchemy
    body = client.patch("/workflows/1", headers=match(made), json={"document": changed}).json()
    assert body["draft_etag"] != made["draft_etag"] and body["has_unpublished_changes"]
    assert inspect(row).attrs.draft.history.has_changes()  # it will be written
    assert publish(client, body).json()["version"] == 2


# --- If-Match ----------------------------------------------------------------------


@pytest.mark.parametrize("method, path, body", [("PATCH", "/workflows/1", {"name": "New"}),
                                                ("POST", "/workflows/1/publish", None)])
def test_saving_and_publishing_need_the_draft_last_read(client, db, store, made, method, path, body):
    commits = db.commits
    for none in ({}, {"If-Match": ""}, {"If-Match": "*"}):
        res = client.request(method, path, headers={**ADMIN, **none}, json=body)
        assert (res.status_code, res.json()["error"]) == (428, "workflows.if_match_required")
    res = client.request(method, path, headers={**ADMIN, "If-Match": "0" * 24}, json=body)
    assert (res.status_code, res.json()["error"]) == (409, "workflows.draft_changed")
    assert (store.rows[1].name, store.versions, db.commits) == ("Leave", [], commits)
    # quoted, as the standard writes it
    quoted = {**ADMIN, "If-Match": f'"{made["draft_etag"]}"'}
    assert client.request(method, path, headers=quoted, json=body).status_code == 200


def test_a_save_over_a_newer_draft_is_refused(client, store, made):
    assert client.patch("/workflows/1", headers=match(made), json={"name": "Tab one"}).status_code == 200
    assert client.patch("/workflows/1", headers=match(made), json={"name": "Tab two"}).status_code == 409
    assert publish(client, made).status_code == 409
    assert store.rows[1].name == "Tab one"


@pytest.mark.parametrize("method, path, body", [("PATCH", "/workflows/1", {"name": "New"}),
                                                ("POST", "/workflows/1/publish", None),
                                                ("POST", "/workflows/1/retire", None)])
def test_the_workflow_is_locked_before_it_is_loaded(client, store, made, method, path, body):
    store.calls.clear()
    client.request(method, path, headers=match(made), json=body)
    assert store.calls[:2] == [("lock", 1, MINE), ("load", 1, MINE)]


def test_the_answer_is_read_back_before_the_lock_goes(client, db, store, made, monkeypatch):
    steps = []
    monkeypatch.setattr(db, "refresh", lambda row: steps.append("read back"))
    monkeypatch.setattr(db, "commit", lambda: steps.append("commit"))
    assert client.patch("/workflows/1", headers=match(made), json={"name": "New"}).status_code == 200
    assert steps == ["read back", "commit"]


# --- a bad document names its field ------------------------------------------------


def node(type_, config=None, **more):
    return {"nodes": [{"id": "a", "type": "end"}, {"id": "b", "type": type_, "config": config or {}, **more}]}


@pytest.mark.parametrize("document, path", [
    # the node's type and the person's kind aren't part of the path
    (node("approval", {"approvers": [{"kind": "manager"}, {"kind": "role", "role_id": "3"}]}),
     ["nodes", 1, "config", "approvers", 1, "role_id"]),
    (node("form", {"assignee": {"kind": "employee", "employee_id": 0}}), ["nodes", 1, "config", "assignee", "employee_id"]),
    (node("approval", {"approvers": [{"kind": "requester"}]}), ["nodes", 1, "config", "approvers", 0]),
    (node("dance"), ["nodes", 1]),
    ({"nodes": [{"id": "a"}]}, ["nodes", 0]),
    # but fields that happen to be called the same are
    (node("approval", approval=1), ["nodes", 1, "approval"]),
    (node("approval", approval={"approval": 1}), ["nodes", 1, "approval"]),
    (node("approval", {"approvers": [{"kind": "role", "role": 1}]}), ["nodes", 1, "config", "approvers", 0, "role"]),
    (node("trigger", {"type": "form_id", "form_id": "x"}), ["nodes", 1, "config", "form_id"]),
    (node("notify", {"params": {"approval": {"nope": []}}}), ["nodes", 1, "config", "params", "approval"]),
    (node("action", {"run": {"action": "submission.set_review_status", "status": "maybe"}}),
     ["nodes", 1, "config", "run", "status"]),
    (node("wait", {"duration": {"amount": 1}}), ["nodes", 1, "config", "duration", "unit"]),
    (node("trigger", {"filter": {">": [float("nan"), 1]}}), ["nodes", 1, "config", "filter"]),
    ({"schema": "workflow/2.0"}, ["schema"]),
    ({"nodes": 5}, ["nodes"]),
    ({"nodes": [], "edges": [{"id": "e", "source": "a", "target": "b"}]}, []),
    ({"nodes": [{"id": "a", "type": "end", "name": "x\u0000"}]}, []),
    ({"nodes": [{"id": "a", "type": "end", "name": "\ud800"}]}, []),
])
def test_a_bad_field_is_named(client, store, made, document, path):
    for method, url, headers in (("POST", "/workflows", ADMIN), ("PATCH", "/workflows/1", match(made))):
        # json.dumps, as httpx refuses NaN and lone surrogates
        res = client.request(method, url, headers={**headers, "Content-Type": "application/json"},
                             content=json.dumps({"name": "Bad", "document": document}))
        assert res.status_code == 422, res.text
        assert ["body", "document", *path] in [e["loc"] for e in res.json()["detail"]]
    assert len(store.rows) == 1 and store.rows[1].name == "Leave"


@pytest.mark.parametrize("document", [[], "text", 5])
def test_a_document_that_is_not_an_object(client, store, document):
    res = client.post("/workflows", headers=ADMIN, json={"name": "Bad", "document": document})
    assert res.status_code == 422 and res.json()["detail"][0]["loc"] == ["body", "document"]


def test_the_name_and_the_document_cannot_be_emptied(client, store, made):
    for body in ({"name": None}, {"name": "  "}, {"document": None}, {"name": "x\u0000"}, {"status": "live"}):
        assert client.patch("/workflows/1", headers=match(made), json=body).status_code == 422, body


def test_too_large_or_too_deep_is_refused(client, store):
    res = client.post("/workflows", headers=ADMIN, json={"name": "Big", "document": {"nodes": ["x" * 512 * 1024]}})
    assert (res.status_code, res.json()["error"]) == (413, "workflows.document_too_large")
    # Arabic counts as the bytes it takes, not as escapes
    res = client.post("/workflows", headers=ADMIN, json={"name": "Big", "document": {"nodes": ["س" * 200 * 1024]}})
    assert res.status_code == 422
    for depth in (900, 5000, 50_000):
        deep = '{"name": "Deep", "document": {"x": ' + "[" * depth + "]" * depth + "}}"
        res = client.post("/workflows", headers={**ADMIN, "Content-Type": "application/json"}, content=deep)
        assert 400 <= res.status_code < 500, depth


def test_what_is_stored_can_always_be_sent_back(client, store):
    # small as sent, past the limit once the defaults are filled in
    nodes = [{"id": f"n{i}", "type": "condition", "config": {"branches": [
        {"id": f"b{j}", "label": "x" * 120} for j in range(20)]}} for i in range(170)]
    document = {"nodes": nodes}
    sent = len(json.dumps(document, separators=(",", ":")))
    kept = len(json.dumps(WorkflowDocument.model_validate(document).to_json(), separators=(",", ":")))
    assert sent < service.MAX_DOCUMENT_KB * 1024 < kept
    res = client.post("/workflows", headers=ADMIN, json={"name": "Big", "document": document})
    assert (res.status_code, res.json()["error"]) == (413, "workflows.document_too_large")
    assert not store.rows


def test_the_document_s_errors_are_in_arabic_too(client, store):
    bad = {"nodes": [{"id": "a", "type": "end"}, {"id": "a", "type": "end"}]}
    ask = {"name": "Bad", "document": bad}
    [english] = client.post("/workflows", headers=ADMIN, json=ask).json()["detail"]
    [arabic] = client.post("/workflows", headers={**ADMIN, "Accept-Language": "ar"}, json=ask).json()["detail"]
    assert english["type"] == arabic["type"] == "duplicate_id"
    assert english["msg"] == "Two nodes have the id a"
    assert arabic["msg"] == "المعرّف a مستخدم أكثر من مرة"


# --- checking and publishing ---------------------------------------------------------


def test_a_check_says_what_is_missing_and_where(client, db, store, issues, made, monkeypatch):
    issues.found.append(Issue(code="workflows.unknown_node", node_id="boss", edge_id="e2",
                              field="config.approvers.0.role_id", params={"edge": "e2", "id": "x"}))
    commits = db.commits
    body = client.post("/workflows/1/check", headers=ADMIN).json()
    assert body == {"issues": [{
        "code": "workflows.unknown_node", "node_id": "boss", "edge_id": "e2", "field": "config.approvers.0.role_id",
        "message": "Edge e2 joins a node that isn't there: x",
    }]}
    [(document, organisation_id, workflow_id)] = issues.asked
    assert (document.to_json(), organisation_id, workflow_id) == (made["document"], MINE, 1)
    assert db.commits == commits

    res = client.post("/workflows/1/publish", headers=match(made, **{"Accept-Language": "ar"}))
    assert (res.status_code, res.json()["error"]) == (422, "workflows.not_publishable")
    [issue] = res.json()["detail"]
    assert issue["node_id"] == "boss" and "غير موجودة" in issue["message"]
    assert (store.rows[1].status, store.versions, logged(db, "workflow.published")) == ("draft", [], [])


def test_publishing_makes_a_version_that_later_edits_leave_alone(client, db, store, made):
    first = publish(client, made).json()
    assert (first["status"], first["version"], first["has_unpublished_changes"]) == ("live", 1, False)
    [event] = logged(db, "workflow.published")
    assert event.data == {"title": "Leave", "nodes": 3, "version": 1}
    assert not [e for e in db.added if isinstance(e, OutboxEvent)]

    # moving a node counts as a change
    moved = copy.deepcopy(first["document"])
    moved["nodes"][0]["position"] = {"x": 40, "y": 0}
    draft = client.patch("/workflows/1", headers=match(first), json={"document": moved}).json()
    assert (draft["status"], draft["version"], draft["has_unpublished_changes"]) == ("live", 1, True)
    assert store.versions[0].document == made["document"]
    assert publish(client, draft).json()["version"] == 2
    assert [v["number"] for v in client.get("/workflows/1/versions", headers=ADMIN).json()] == [2, 1]
    old = client.get("/workflows/1/versions/1", headers=ADMIN).json()
    assert old["document"] == made["document"] and old["published_by"] == 1
    res = client.get("/workflows/1/versions/3", headers=ADMIN)
    assert (res.status_code, res.json()["error"]) == (404, "workflows.version_not_found")


def test_nothing_to_publish(client, store, made):
    live = publish(client, made).json()
    res = publish(client, live)
    assert (res.status_code, res.json()["error"]) == (409, "workflows.nothing_to_publish")
    assert len(store.versions) == 1


def test_a_retired_workflow_can_go_live_again_with_its_version(client, db, store, issues, made):
    res = client.post("/workflows/1/retire", headers=ADMIN)
    assert (res.status_code, res.json()["error"]) == (409, "workflows.not_live")  # a draft
    publish(client, made)
    retired = client.post("/workflows/1/retire", headers=ADMIN).json()
    assert (retired["status"], retired["version"], len(store.versions)) == ("retired", 1, 1)
    [event] = logged(db, "workflow.retired")
    assert event.data["version"] == 1
    assert client.post("/workflows/1/retire", headers=ADMIN).status_code == 409

    # its form may be gone by now
    issues.found.append(Issue(code="workflows.not_found", node_id="start", edge_id=None, field=None, params={}))
    assert publish(client, retired).status_code == 422 and store.rows[1].status == "retired"
    issues.found.clear()
    again = publish(client, retired).json()
    assert (again["status"], again["version"], len(store.versions)) == ("live", 1, 1)
    # a changed one gets a new version
    retired = client.post("/workflows/1/retire", headers=ADMIN).json()
    changed = client.patch("/workflows/1", headers=match(retired), json={"document": {**LEAVE, "edges": []}}).json()
    assert changed["status"] == "retired"
    assert publish(client, changed).json()["version"] == 2


def test_a_page_from_before_it_was_retired_cannot_put_it_live_again(client, store, made):
    live = publish(client, made).json()
    assert client.post(f"/workflows/{made['id']}/retire", headers=ADMIN).status_code == 200
    res = publish(client, live)
    assert (res.status_code, res.json()["error"]) == (409, "workflows.draft_changed")
    assert store.rows[made["id"]].status == "retired"


def test_the_node_types_are_served(client):
    types = client.get("/workflows/node-types", headers=ADMIN).json()
    assert len(types) == 10 and {"type", "ports", "schema", "sample"} <= set(types[0])


# --- the queries --------------------------------------------------------------------


class Recorder:
    """Keeps the SQL a repository function sends."""

    def __init__(self):
        self.sent = []

    def execute(self, statement):
        self.sent.append(str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})))
        return self

    scalars = execute

    def scalar(self, statement):
        self.execute(statement)

    def all(self):
        return []

    def scalar_one_or_none(self):
        return None

    def __iter__(self):
        return iter([])


@pytest.mark.parametrize("call", [
    lambda db: repository.lock_workflow(db, 1, MINE),
    lambda db: repository.get_workflow(db, 1, MINE),
    lambda db: repository.list_workflows(db, MINE, status="live", q="50%"),
    lambda db: repository.list_versions(db, 1, MINE),
    lambda db: repository.get_version(db, 1, 1, MINE),
    lambda db: repository.live_versions(db, MINE),
    lambda db: repository.live_documents(db, [1, 2], MINE),
    lambda db: repository.names_in_organisation(db, [1, 2], MINE),
])
def test_every_query_is_for_one_organisation(call):
    db = Recorder()
    call(db)
    assert db.sent and all("workflows.organisation_id = 10" in sql.split("WHERE", 1)[1] for sql in db.sent)


def test_what_runs_is_live_and_its_current_version():
    db = Recorder()
    assert repository.live_versions(db, MINE) == [] and repository.live_documents(db, [1], MINE) == {}
    assert all("workflows.status = 'live'" in sql for sql in db.sent)
    assert "workflow_versions.id = workflows.current_version_id" in db.sent[0]
    assert db.sent[0].endswith("ORDER BY workflows.id") and "workflows.draft" not in db.sent[0]
    db.sent.clear()
    assert repository.live_documents(db, [], MINE) == {} and db.sent == []


def test_the_lock_holds_the_row():
    db = Recorder()
    repository.lock_workflow(db, 1, MINE)
    assert db.sent[0].endswith("FOR UPDATE")


# --- the migration ------------------------------------------------------------------

BEFORE, WORKFLOWS = "9c0d1e2f3a4b", "0d1e2f3a4b5c"


def test_the_migration_makes_the_tables_the_models_describe():
    sql = render("upgrade", BEFORE, WORKFLOWS)
    for model in (Workflow, WorkflowVersion):
        [body] = re.findall(rf"CREATE TABLE {model.__tablename__} \((.*?)\n\);", sql, re.S)
        columns = re.findall(r"^\s+(\w+) (?:SERIAL|INTEGER|VARCHAR|TEXT|JSONB|TIMESTAMP)(.*?),?\s*$", body, re.M)
        assert {name: "NOT NULL" not in rest for name, rest in columns} == {
            c.name: c.nullable for c in model.__table__.c
        }
    assert "CHECK (status IN ('draft', 'live', 'retired'))" in sql
    assert "UNIQUE (workflow_id, number)" in sql
    assert "FOREIGN KEY(workflow_id) REFERENCES workflows (id) ON DELETE CASCADE" in sql
    assert "CREATE INDEX ix_workflows_organisation_status ON workflows (organisation_id, status);" in sql


def test_the_rights_and_policies_of_the_new_tables():
    sql = render("upgrade", BEFORE, WORKFLOWS)
    assert sql.index("SET LOCAL lock_timeout") < sql.index("CREATE TABLE workflows")
    rights = {t: given for given, t in re.findall(r"GRANT ([A-Z, ]+) ON public\.(\w+) TO cx_app;", sql)}
    # a published version can't be changed or deleted by the API
    assert rights == {"workflows": "SELECT, INSERT, UPDATE", "workflow_versions": "SELECT, INSERT"}
    policies = dict(re.findall(r"CREATE POLICY cx_organisation ON public\.(\w+) TO cx_app USING \((.*?)\) WITH CHECK", sql))
    assert policies["workflows"].startswith("workflows.organisation_id = ")
    assert policies["workflow_versions"].startswith(
        "(SELECT workflows.organisation_id FROM public.workflows WHERE workflows.id = workflow_versions.workflow_id) = ")
    assert sql.count("ENABLE ROW LEVEL SECURITY") == 2


def test_the_new_permissions_go_to_every_admin_role_and_leave_with_the_downgrade():
    up, down = render("upgrade", BEFORE, WORKFLOWS), render("downgrade", WORKFLOWS, BEFORE)
    assert re.findall(r"SELECT 'workflows', '(\w+)'", up) == ["read", "update", "publish"]
    assert "INSERT INTO role_permissions" in up and "WHERE r.is_system" in up
    steps = ["SET LOCAL lock_timeout", "DELETE FROM role_permissions", "DELETE FROM permissions",
             "DROP CONSTRAINT fk_workflows_current_version_id", "DROP TABLE workflow_versions", "DROP TABLE workflows"]
    places = [down.index(s) for s in steps]
    assert places == sorted(places)
