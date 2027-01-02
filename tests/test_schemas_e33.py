"""E3.3: the schema registry (T3.3.1) and the node catalogue (T3.3.3)."""

import pytest
from pydantic import ValidationError

from common.services.rules import validate
from modules.forms.service import snapshot_of
from modules.schemas import service
from modules.schemas.dto import Chart, Dashboard, FormVersionSnapshot, Query, Table
from modules.workflows import catalogue
from modules.workflows.document import WorkflowDocument, output_ports
from tests.conftest import customer_token, employee_token, make_form

NODE_TYPES = {
    "trigger", "condition", "approval", "task", "form", "action", "notify", "wait", "sub_workflow", "end",
}
QUERY = {
    "schema": "query/1.0",
    "source": {"type": "form", "form_id": 1},
    "measures": [{"name": "responses", "agg": "count"}],
    "dimensions": [{"field": "date", "bucket": "month"}],
    "filters": {"==": [{"var": "q.type"}, "annual"]},
    "sort": [{"by": "responses", "direction": "desc"}],
}
CHART = {"schema": "chart/1.0", "type": "bar", "query": QUERY}
DOCUMENTS = {
    "workflow/1.0": {"schema": "workflow/1.0"},
    "query/1.0": QUERY,
    "chart/1.0": CHART,
    "dashboard/1.0": {
        "schema": "dashboard/1.0",
        "widgets": [{"id": "w1", "chart": CHART}],
        "filters": [{"id": "f1", "dimension": "unit"}],
    },
    "table/1.0": {"schema": "table/1.0", "columns": [{"key": "name", "type": "text"}]},
}


def _walk(node):
    yield node
    for child in node.values() if isinstance(node, dict) else node if isinstance(node, list) else []:
        yield from _walk(child)


def _assert_self_contained(schema: dict):
    assert schema["$id"] and schema["title"]
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    for node in _walk(schema):
        if not isinstance(node, dict):
            continue
        assert "x-cx-rule" not in node
        ref = node.get("$ref")
        if ref is not None:
            assert ref.startswith("#/"), ref
            target = schema
            for part in ref[2:].split("/"):
                assert part in target, ref
                target = target[part]


# --- GET /schemas -------------------------------------------------------------


def test_every_schema_is_served_to_any_employee(client):
    response = client.get("/schemas", headers=employee_token())
    assert response.status_code == 200
    served = {s["name"]: s for s in response.json()["schemas"]}
    assert set(served) == {"workflow", "query", "chart", "dashboard", "measure", "table", "rule", "form-version"}
    assert {n for n, s in served.items() if s["read_only"]} == {"form-version"}
    for entry in served.values():
        assert entry["version"] == "1.0"
        _assert_self_contained(entry["schema"])
    assert len({s["schema"]["$id"] for s in served.values()}) == len(served)


def test_schemas_are_the_same_for_every_organisation(client):
    # nothing of an organisation's is in them: no database is read
    one = client.get("/schemas", headers=employee_token(organisation_id=10))
    other = client.get("/schemas", headers=employee_token(organisation_id=11))
    assert one.json() == other.json()


def test_schemas_need_a_signed_in_employee(client):
    assert client.get("/schemas").status_code == 401
    assert client.get("/schemas", headers=customer_token()).status_code == 401


def test_schemas_are_built_once():
    assert service.schemas() is service.schemas()


def test_rule_fields_refer_to_the_rule_format():
    schemas = {s.name: s.schema_ for s in service.schemas()}
    workflow = schemas["workflow"]
    trigger = workflow["$defs"]["TriggerConfig"]["properties"]
    assert {"$ref": "#/$defs/rule"} in trigger["filter"]["anyOf"]
    assert list(trigger["fields"]["patternProperties"].values()) == [{"$ref": "#/$defs/rule"}]
    assert trigger["fields"]["additionalProperties"] is False
    assert workflow["$defs"]["operation"] == schemas["rule"]["$defs"]["operation"]
    assert {"$ref": "#/$defs/rule"} in schemas["query"]["properties"]["filters"]["anyOf"]


# --- reading stored documents -------------------------------------------------


@pytest.mark.parametrize("name", DOCUMENTS)
def test_read_picks_the_model_and_round_trips(name):
    stored = service.read(DOCUMENTS[name]).to_json()
    assert stored["schema"] == name
    assert service.read(stored).to_json() == stored


@pytest.mark.parametrize("document", [
    {}, {"schema": None}, {"schema": 1}, {"schema": "workflow"}, {"schema": "report/1.0"},
    {"schema": "workflow/2.0"}, {"schema": "workflow/0.9"}, {"schema": "query/1.1"}, [], None,
])
def test_read_refuses_an_unknown_schema_or_version(document):
    with pytest.raises(ValueError):
        service.read(document)


@pytest.mark.parametrize("model, change", [
    (Query, {"measures": []}),
    (Query, {"measures": [{"name": "total", "agg": "sum"}]}),
    (Query, {"measures": [{"name": "n", "agg": "count"}, {"name": "n", "agg": "count"}]}),
    (Query, {"sort": [{"by": "nothing"}]}),
    (Query, {"filters": {"nope": []}}),
    (Query, {"limit": 10_001}),
    (Query, {"organisation_id": 11}),
])
def test_a_bad_query_is_refused(model, change):
    with pytest.raises(ValidationError):
        model.model_validate({**QUERY, **change})


def test_bad_charts_dashboards_and_tables_are_refused():
    widget = {"id": "w1", "chart": CHART}
    column = {"key": "name", "type": "text"}
    for model, document in [
        (Chart, {**CHART, "type": "radar"}),
        (Dashboard, {"widgets": [widget, widget]}),
        (Dashboard, {"widgets": [{**widget, "x": 8, "w": 6}]}),
        (Table, {"columns": []}),
        (Table, {"columns": [column, column]}),
    ]:
        with pytest.raises(ValidationError):
            model.model_validate(document)


# --- form-version/1.0 ---------------------------------------------------------


def test_a_snapshot_as_stored_today_is_described():
    snapshot = snapshot_of(make_form())
    FormVersionSnapshot.model_validate(snapshot)
    schema = next(s.schema_ for s in service.schemas() if s.name == "form-version")
    assert set(snapshot) <= set(schema["properties"])
    assert set(snapshot["fields"][0]) == set(schema["$defs"]["SnapshotField"]["properties"])


def test_an_old_snapshot_is_described_too():
    # version 1 as the migration wrote it: no scoring, tags or visible_if,
    # branching on the question, and a section without the newer keys
    FormVersionSnapshot.model_validate({
        "type": "exam",
        "sections": [{"id": 1, "title": "A"}],
        "fields": [{
            "id": 1, "key": "k", "question": "Q", "type": "boolean", "options": None,
            "right_answer": None, "order": 0, "help_text": None, "is_required": True,
            "score_weight": 1.0, "section_id": 1, "branching": {"true": "end"}, "config": None,
        }],
    })
    schema = next(s.schema_ for s in service.schemas() if s.name == "form-version")
    assert set(schema["required"]) == {"type", "fields"}
    assert all(n.get("additionalProperties") is not False for n in _walk(schema["$defs"]["SnapshotField"])
               if isinstance(n, dict))


# --- the node catalogue -------------------------------------------------------


def test_every_node_type_has_a_schema_and_a_valid_sample():
    nodes = catalogue.node_types()
    assert {n.type for n in nodes} == NODE_TYPES and len(nodes) == len(NODE_TYPES)
    document = WorkflowDocument.model_validate({"nodes": [n.sample for n in nodes]})
    for entry, node in zip(nodes, document.nodes):
        assert node.type == entry.type
        _assert_self_contained(entry.schema_)
        for rule in getattr(node.config, "fields", {}).values():
            validate(rule)


def test_ports_agree_with_the_document():
    for entry in catalogue.node_types():
        dropped = WorkflowDocument.model_validate(
            {"nodes": [{"id": "a", "type": entry.type}]}
        ).nodes[0]
        assert entry.ports == output_ports(dropped)
        sample = WorkflowDocument.model_validate({"nodes": [entry.sample]}).nodes[0]
        if not entry.dynamic_ports:
            assert entry.ports == output_ports(sample)
    assert {n.type for n in catalogue.node_types() if n.dynamic_ports} == {"condition", "approval", "wait"}


BAD_FIELDS = {
    "trigger": (("events",), ["form.deleted"]),
    "condition": (("branches", 0, "id"), "has space"),
    "approval": (("approvers", 0, "levels"), 0),
    "task": (("assignees", 0, "role_id"), "1"),
    "form": (("form_id",), -1),
    "action": (("run", "status"), "done"),
    "notify": (("channels", 0), "pigeon"),
    "wait": (("duration", "amount"), 0),
    "sub_workflow": (("workflow_id",), 2**31),
    "end": (("outcome",), "maybe"),
}


@pytest.mark.parametrize("type_", sorted(NODE_TYPES))
def test_a_bad_field_is_refused_with_its_path(type_):
    sample = next(n.sample for n in catalogue.node_types() if n.type == type_)
    path, value = BAD_FIELDS[type_]
    node = {**sample, "config": _with(sample["config"], path, value)}
    with pytest.raises(ValidationError) as error:
        WorkflowDocument.model_validate({"nodes": [node]})
    loc = error.value.errors()[0]["loc"]
    # the union tags pydantic puts in the loc aside, it names the field
    assert loc[:2] == ("nodes", 0)
    walked = iter(loc)
    assert all(part in walked for part in ("config", *path)), loc


def _with(data, path, value):
    head, *rest = path
    copy = list(data) if isinstance(data, list) else dict(data)
    copy[head] = _with(copy[head], rest, value) if rest else value
    return copy
