"""Permission matrix, as plain unit tests on the existing harness.

1. Static: each guarded route's required permission should match its
   resource and HTTP method (GET->read, POST->create, PATCH/PUT->update,
   DELETE->delete), and every permission it needs should be one a role can
   actually hold.
2. Runtime: an employee holding only the default "agent" role's permissions
   gets 403 on every GET/DELETE route that needs a permission they lack, and
   is not refused on the ones they hold.
"""

import re

import pytest
from fastapi.routing import APIRoute

import main
from modules.roles.permissions import DEFAULT_ROLES, PermissionKey
from tests.conftest import employee_token

METHOD_ACTION = {"GET": "read", "POST": "create", "PATCH": "update", "PUT": "update", "DELETE": "delete"}
HOLDABLE = {f"{r}:{a}" for r, a in PermissionKey.all_pairs()}
AGENT = next(keys for name, _, keys in DEFAULT_ROLES if name == "agent")
AGENT_PERMS = {f"{r}:{a}" for r, a in AGENT}


def _needed(endpoint):
    for cell in endpoint.__closure__ or []:
        fn = cell.cell_contents
        if callable(fn) and getattr(fn, "__name__", "") == "_check":
            for c in fn.__closure__:
                if isinstance(c.cell_contents, tuple):
                    return c.cell_contents
    return None


GUARDED = [
    (method, r.path, _needed(r.endpoint))
    for r in main.app.routes
    if isinstance(r, APIRoute) and hasattr(r.endpoint, "__wrapped__")
    for method in sorted(r.methods)
]


# data tables (T3.4.5): read or update lets a caller in, and the table's own
# access list decides the rest, so writing a row needs no more than that
REACH_TABLES = ("data_tables:read", "data_tables:update")

# Deliberate departures from "resource:<action for the HTTP method>".
EXCEPTIONS = {
    **{(method, path): REACH_TABLES for method, path in (
        ("GET", "/data-tables"), ("GET", "/data-tables/{table_id}"), ("GET", "/data-tables/{table_id}/rows"),
        ("GET", "/data-tables/{table_id}/rows/{row_id}"), ("POST", "/data-tables/{table_id}/rows"),
        ("PATCH", "/data-tables/{table_id}/rows/{row_id}"), ("DELETE", "/data-tables/{table_id}/rows/{row_id}"),
        # importing writes rows, exporting and the template read them (E4.3)
        ("GET", "/data-tables/{table_id}/import/template"), ("POST", "/data-tables/{table_id}/import"),
        ("GET", "/data-tables/{table_id}/export"),
    )},
    ("POST", "/data-tables"): "data_tables:update",
    # datasets (E4.6): the same, with the dataset's own list of roles. Making
    # one and reading it again are editing
    ("GET", "/datasets"): ("datasets:read", "datasets:update"),
    ("GET", "/datasets/{dataset_id}"): ("datasets:read", "datasets:update"),
    ("POST", "/datasets/file"): "datasets:update",
    ("POST", "/datasets/url"): "datasets:update",
    ("POST", "/datasets/database"): "datasets:update",
    ("POST", "/datasets/{dataset_id}/refresh"): "datasets:update",
    # asked before changing or deleting a table, by whoever may (E4.3)
    ("GET", "/data-tables/{table_id}/versions"): "data_tables:update",
    ("GET", "/data-tables/{table_id}/usage"): ("data_tables:update", "data_tables:delete"),
    # dashboards (E3.8): making one is editing, and a chart's query only reads.
    # Whoever saved a query may delete it with update (checked in the service)
    ("POST", "/dashboards"): "dashboards:update",
    ("POST", "/dashboards/query"): "dashboards:read",
    ("POST", "/dashboards/queries"): "dashboards:update",
    ("DELETE", "/dashboards/queries/{query_id}"): ("dashboards:update", "dashboards:delete"),
    # adding or removing a role's permissions edits the role
    ("POST", "/roles/{role_id}/permissions"): "roles:update",
    ("DELETE", "/roles/{role_id}/permissions/{permission_id}"): "roles:update",
    # drafting a form with AI is part of creating one
    ("POST", "/ai/forms/generate"): "forms:create",
    # and so is having AI review its questions (T2.10.14)
    ("POST", "/ai/forms/review"): "forms:create",
    # a dry run reads the form: it saves nothing (T2.10.26)
    ("POST", "/forms/{form_id}/dry-run"): "forms:read",
    # testing a connection signs in; retrying a failed response sends it again (T2.10.20)
    ("POST", "/connectors/{connection_id}/test"): "connectors:update",
    ("POST", "/connectors/{connection_id}/links/{link_id}/retry"): "connectors:update",
    # workflows have no create (E3.3): making one is editing. A check only reads,
    # and turning one on or off is a permission of its own
    ("POST", "/workflows"): "workflows:update",
    ("POST", "/workflows/{workflow_id}/check"): "workflows:read",
    # a simulation tries the draft out, for who edits it (E4.4)
    ("POST", "/workflows/{workflow_id}/simulate"): "workflows:update",
    ("POST", "/workflows/{workflow_id}/publish"): "workflows:publish",
    ("POST", "/workflows/{workflow_id}/retire"): "workflows:publish",
    # who may decide what runs may also hand its tasks to someone else (E3.5),
    # and stop a run or start it again (E4.1); a run is part of its workflow
    ("POST", "/workflow-tasks/{task_id}/reassign"): "workflows:publish",
    ("GET", "/workflow-instances"): "workflows:read",
    ("GET", "/workflow-instances/stuck"): "workflows:read",
    ("GET", "/workflow-instances/{instance_id}"): "workflows:read",
    ("GET", "/workflow-instances/{instance_id}/path"): "workflows:read",
    ("POST", "/workflow-instances/{instance_id}/cancel"): ("workflows:read", "workflows:publish"),
    ("POST", "/workflow-instances/{instance_id}/retry"): ("workflows:read", "workflows:publish"),
    # a new pairing code changes the kiosk: the old tablet stops working (T2.10.18)
    ("POST", "/kiosks/{kiosk_id}/pairing"): "kiosks:update",
    # assigning a form to customers (T2.5.7) means seeing them; changing the
    # assignments also needs the right to manage the form (checked in the service)
    ("GET", "/forms/{form_id}/customer-assignments"): "customers:read",
    ("POST", "/forms/{form_id}/customer-assignments"): "customers:read",
    ("POST", "/forms/{form_id}/customer-assignments/invitations"): "customers:read",
    ("DELETE", "/forms/{form_id}/customer-assignments/{assignment_id}"): "customers:read",
    # emailing an employee a reset link is part of managing their account
    ("POST", "/passwords/employees/{employee_id}/reset-link"): "employees:update",
    # asked before changing the account, by whoever may
    ("GET", "/employees/{employee_id}/open-tasks"): "employees:update",
}
# Needs tenants:*, which no role can hold since platform admin became a flag
# (E0.2); the router is to be unmounted (E0.3).
DEAD_ROUTES = "/platform-configs"


def _resource(path):
    first = path.strip("/").split("/")[0]
    return first.replace("-", "_")


@pytest.mark.parametrize("method, path, needed", GUARDED, ids=[f"{m} {p}" for m, p, _ in GUARDED])
def test_permission_matches_route(method, path, needed):
    if path.startswith(DEAD_ROUTES):
        pytest.skip("platform-configs: unusable until unmounted (E0.3)")
    if (method, path) in EXCEPTIONS:
        expected = EXCEPTIONS[(method, path)]
        assert needed == (expected if isinstance(expected, tuple) else (expected,))
        return
    problems = []
    for perm in needed:
        resource, action = perm.split(":")
        if perm not in HOLDABLE:
            problems.append(f"{perm} is not a permission any role can hold")
        if resource != _resource(path):
            problems.append(f"{perm} guards a /{_resource(path)} route")
        if action != METHOD_ACTION[method]:
            problems.append(f"{perm} on a {method} (expected :{METHOD_ACTION[method]})")
    assert not problems, "; ".join(problems)


SAMPLE = {"uuid": "00000000-0000-0000-0000-000000000001", "int": "1"}


def _fill(path):
    return re.sub(r"\{(\w+)\}", lambda m: SAMPLE["uuid"] if m.group(1) in {
        "keyword_id", "mention_id", "rule_id", "delivery_id", "config_id", "tenant_id"} else SAMPLE["int"],
        path.replace("{kind}", "table"))


RUNTIME = [(m, p, n) for m, p, n in GUARDED if m in ("GET", "DELETE")]


@pytest.mark.parametrize("method, path, needed", RUNTIME, ids=[f"{m} {p}" for m, p, _ in RUNTIME])
def test_agent_is_refused_exactly_where_their_role_says(client, method, path, needed):
    url = _fill(path)
    if "tenant" not in url and _resource(path) in {"keywords", "mentions", "notification_rules",
                                                   "notification_deliveries", "platform_configs"} and "{" not in path:
        url += f"?tenant_id={SAMPLE['uuid']}"
    lacks = not set(needed) <= AGENT_PERMS
    try:
        res = client.request(method, url, headers=employee_token(organisation_id=10, permissions=sorted(AGENT_PERMS)))
    except (AssertionError, AttributeError) as exc:
        # past the permission check and on to the (fake) database: not refused
        assert ("unexpected query" in str(exc) or "FakeSession" in str(exc)) and not lacks, str(exc)
        return
    if lacks:
        assert res.status_code == 403, f"agent lacks {needed} but got {res.status_code}"
    else:
        assert res.status_code != 403, f"agent holds {needed} but was refused"
