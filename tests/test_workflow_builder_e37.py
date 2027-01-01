"""E3.7, what the builder asks besides the workflow itself: the names of what
a draft refers to, a form's questions for its rules, and who published a
version. None of it may tell of another organisation, or of a form's answers."""

import copy
from types import SimpleNamespace

import pytest

from modules.employees import repository as employees_repo
from modules.forms import repository as forms_repo
from modules.forms.dto import QUESTION_CONFIG_SCHEMAS
from modules.forms.model import SNAPSHOT_FIELD_ATTRS
from modules.roles import repository as roles_repo
from modules.units import repository as units_repo
from modules.workflows import checks, context, repository
from modules.workflows.document import WorkflowDocument
from tests.conftest import employee_token
from tests.test_workflows_e33 import (  # noqa: F401  (fixtures)
    ADMIN, MINE, OTHER, OTHER_ADMIN, Recorder, issues, made, match, publish, store,
)

# an admin finds everybody in the pickers; WATCHER only looks after workflows
READER = employee_token(id=4, organisation_id=MINE, permissions=["workflows:read"], is_admin=True)
WATCHER = employee_token(id=4, organisation_id=MINE, permissions=["workflows:read"], unit_id=3, assigned_unit_ids=[3])
# (organisation, id) -> name, of everything that exists
ROWS = {
    "forms": {(MINE, 7): "Leave", (MINE, 8): "Fix", (OTHER, 70): "Their form"},
    "roles": {(MINE, 1): "HR", (MINE, 2): "Finance", (OTHER, 11): "Their role"},
    "units": {(MINE, 3): "Cairo", (MINE, 4): "Giza", (MINE, 5): "Luxor", (OTHER, 12): "Their unit"},
    "employees": {(MINE, 1): "Ada Admin", (MINE, 6): "Sam Head", (OTHER, 13): "Their person"},
    "workflows": {(MINE, 9): "Next", (OTHER, 14): "Their workflow"},
}
REPOSITORIES = {
    "forms": forms_repo, "roles": roles_repo, "units": units_repo, "employees": employees_repo,
    "workflows": repository,
}
UNIT_OF = {1: 4, 6: 3}  # each employee's
# the queries themselves, before the fixture stands in for them
QUERIES = {kind: repo.names_in_organisation for kind, repo in REPOSITORIES.items()}


@pytest.fixture
def names(monkeypatch, store):  # noqa: F811
    """The five queries over ROWS; the list says what each was asked."""
    asked = []

    def of(kind):
        def find(db, ids, organisation_id, *, within=None, unit_ids=None):
            asked.append((kind, set(ids), organisation_id))
            return {
                i: ROWS[kind][organisation_id, i] for i in ids if (organisation_id, i) in ROWS[kind]
                and (within is None or i in within) and (unit_ids is None or UNIT_OF[i] in unit_ids)
            }
        return find

    for kind, repo in REPOSITORIES.items():
        monkeypatch.setattr(repo, "names_in_organisation", of(kind))
    return asked


def node(id, type, **config):
    return {"id": id, "type": type, "config": config}


def everywhere() -> dict:
    """A document that refers to a row in every place it can."""
    is_unit = {"==": [{"var": "requester.unit"}, 5]}
    return {"schema": "workflow/1.0", "nodes": [
        node("t", "trigger", form_id=7, filter={"in": [{"var": "requester.role"}, [2, 11]]}),
        node("a", "approval", approvers=[{"kind": "role", "role_id": 1, "unit_id": 3}], deadline={
            "amount": 1, "escalation": {"kind": "notify", "recipients": [{"kind": "employee", "employee_id": 6}]},
        }),
        node("b", "approval", approvers=[{"kind": "manager"}], deadline={
            "amount": 1, "escalation": {"kind": "reassign", "to": {"kind": "unit_head", "unit_id": 4}},
        }),
        node("c", "condition", branches=[{"id": "x", "when": {"and": [is_unit, {">": [{"var": "q.days"}, 777]}]}}]),
        node("f", "form", form_id=8, assignee={"kind": "requester"}),
        node("s", "sub_workflow", workflow_id=9),
    ], "edges": []}


def save(client, body, document):
    res = client.patch(f"/workflows/{body['id']}", headers=match(body), json={"document": document})
    assert res.status_code == 200, res.text
    return res.json()


def references(client, query="", headers=READER):
    res = client.get(f"/workflows/1/references{query}", headers=headers)
    assert res.status_code == 200, res.text
    found = res.json()
    assert found.pop("tables") == {}  # test_workflow_tables_e43
    return found


# --- the names of what it refers to --------------------------------------------------


def test_every_place_that_names_a_row_is_found(client, made, names):  # noqa: F811
    save(client, made, everywhere())
    assert references(client) == {
        "forms": {"7": "Leave", "8": "Fix"},
        "roles": {"1": "HR", "2": "Finance"},  # 11 is in the rule too, and is another organisation's
        "units": {"3": "Cairo", "4": "Giza", "5": "Luxor"},
        "employees": {"6": "Sam Head"},
        "workflows": {"9": "Next"},
    }
    # one query per kind, each for the caller's organisation
    assert sorted(kind for kind, _, _ in names) == sorted(ROWS) and {org for _, _, org in names} == {MINE}


@pytest.mark.parametrize("kind, theirs, config", [
    ("forms", 70, node("n", "form", form_id=70)),
    ("roles", 11, node("n", "approval", approvers=[{"kind": "role", "role_id": 11}])),
    ("units", 12, node("n", "task", assignees=[{"kind": "unit_head", "unit_id": 12}])),
    ("employees", 13, node("n", "notify", recipients=[{"kind": "employee", "employee_id": 13}])),
    ("workflows", 14, node("n", "sub_workflow", workflow_id=14)),
])
def test_another_organisation_s_id_typed_into_a_draft_names_nothing(client, made, names, kind, theirs, config):  # noqa: F811
    save(client, made, {"nodes": [config]})
    answer = references(client)
    assert answer == dict.fromkeys(ROWS, {})
    # it was looked for, in the caller's organisation, so it reads as one that doesn't exist
    assert (kind, {theirs}, MINE) in names
    assert "Their" not in str(answer)


@pytest.mark.parametrize("kind", QUERIES)
def test_each_query_filters_on_the_organisation_itself(kind):
    db = Recorder()
    QUERIES[kind](db, [1, 2], MINE)
    [sql] = db.sent
    assert f"{kind}.organisation_id = {MINE}" in sql.split("WHERE", 1)[1]
    # only the name leaves the database
    columns = {"employees": "employees.id, employees.first_name, employees.last_name"}.get(kind, f"{kind}.id, {kind}.name")
    assert " ".join(sql.split()).startswith(f"SELECT {columns} FROM {kind}")
    db.sent.clear()
    assert QUERIES[kind](db, [], MINE) == {} and db.sent == []


def caller(*permissions, units=(3,), **more):
    return employee_token(
        id=4, organisation_id=MINE, permissions=["workflows:read", *permissions], unit_id=units[0] if units else None,
        assigned_unit_ids=units, **more,
    )


ALL_FORMS, ALL_UNITS = {"7": "Leave", "8": "Fix"}, {"3": "Cairo", "4": "Giza", "5": "Luxor"}
EVERYBODY = {"1": "Ada Admin", "6": "Sam Head"}


@pytest.mark.parametrize("headers, forms, units, employees", [
    (READER, ALL_FORMS, ALL_UNITS, EVERYBODY),
    (WATCHER, {}, {"3": "Cairo"}, {"6": "Sam Head"}),
    (caller("workflows:update", "workflows:publish"), {}, {"3": "Cairo"}, {"6": "Sam Head"}),
    (caller(units=()), {}, {}, {}),
    # who picks people anywhere in the organisation
    *((caller(p), {}, {"3": "Cairo"}, EVERYBODY)
      for p in ("employees:create", "employees:update", "units:create", "units:update")),
    (caller("employees:read", "units:read", "kiosks:update"), {}, {"3": "Cairo"}, {"6": "Sam Head"}),
    (caller("forms:read", units=(4, 5)), ALL_FORMS, {"4": "Giza", "5": "Luxor"}, {"1": "Ada Admin"}),
])
def test_a_typed_id_names_only_what_the_caller_can_find_already(
    client, made, names, headers, forms, units, employees,  # noqa: F811
):
    """Someone may write any id into a draft: that must not be a way to read names."""
    document = everywhere()
    document["nodes"].append(node("more", "notify", recipients=[{"kind": "employee", "employee_id": 1}]))
    save(client, made, document)
    assert references(client, headers=headers) == {
        "forms": forms, "units": units, "employees": employees,
        "roles": {"1": "HR", "2": "Finance"}, "workflows": {"9": "Next"},
    }


def test_the_pickers_limits_are_in_the_query():
    db = Recorder()
    assert QUERIES["employees"](db, [1], MINE, unit_ids=[]) == QUERIES["units"](db, [1], MINE, within=[]) == {}
    assert db.sent == []
    QUERIES["employees"](db, [1, 6], MINE, unit_ids=[3, 4])
    QUERIES["units"](db, [1, 6], MINE, within=[3, 4])
    people, units = (sql.split("WHERE", 1)[1] for sql in db.sent)
    assert "employees.unit_id IN (3, 4)" in people and "units.id IN (3, 4)" in units


def test_a_published_version_has_its_own(client, made, names):  # noqa: F811
    first = publish(client, made).json()  # refers to form 7 and role 3
    save(client, first, {"nodes": [node("n", "form", form_id=8)]})
    assert references(client)["forms"] == {"8": "Fix"}
    assert references(client, "?version=1")["forms"] == {"7": "Leave"}
    for number in (0, 2, 99):
        res = client.get(f"/workflows/1/references?version={number}", headers=READER)
        assert (res.status_code, res.json()["error"]) == (404, "workflows.version_not_found")


def test_another_organisation_s_workflow_has_none(client, made, names):  # noqa: F811
    assert publish(client, made).status_code == 200
    names.clear()
    for query in ("", "?version=1"):
        res = client.get(f"/workflows/1/references{query}", headers=OTHER_ADMIN)
        assert (res.status_code, res.json()["error"]) == (404, "workflows.not_found")
    assert names == []
    nobody = employee_token(organisation_id=MINE, permissions=["workflows:update", "workflows:publish"], is_admin=True)
    assert client.get("/workflows/1/references", headers=nobody).status_code == 403


@pytest.mark.parametrize("rule, expected", [
    ({"==": [{"var": "requester.unit"}, 5]}, [("unit", 5)]),
    ({"!=": [6, {"var": "subject.unit"}]}, [("unit", 6)]),
    ({"in": [{"var": ["unit.id", 0]}, [1, 2]]}, [("unit", 1), ("unit", 2)]),
    ({"or": [{"not": {"==": [{"var": "requester.role"}, 3]}}, True]}, [("role", 3)]),
    # not ids: other paths, other values, and numbers no row can have
    ({"==": [{"var": "requester.id"}, 5]}, []), ({"==": [{"var": "unit.name"}, 5]}, []),
    ({"in": [{"var": "requester.unit"}, [True, "7", 0, -1, 1.5, 2**31, None]]}, []),
    (None, []), (5, []),
])
def test_the_ids_a_rule_compares_with(rule, expected):
    assert sorted(context.compared_ids(rule)) == expected


def test_the_check_and_the_names_read_the_same_places():
    used = checks.ids_used(WorkflowDocument.model_validate(everywhere()))
    assert dict(used) == {
        "form": {7, 8}, "role": {1, 2, 11}, "unit": {3, 4, 5}, "employee": {6}, "workflow": {9},
    }


# --- a form's questions --------------------------------------------------------------

# each value that must not leave the form
HIDDEN = [
    "ANSWERKEY", "ACCEPTED", "FEEDBACK", "987.5", "GRADING", "REQUIREDIF", "VISIBLEIF", "HELPTEXT", "TAGGED",
    "PATTERN", "BRANCHED", "ALTTEXT", "SETTINGSECRET", "SCORESECRET", "max_mb",
]


def question(id, key, type, **more):
    """A question of a snapshot, with something secret under every other key."""
    return {
        "id": id, "key": key, "question": f"{key}?", "type": type, "options": None, "right_answer": "ANSWERKEY",
        "order": id, "help_text": "HELPTEXT", "is_required": True, "score_weight": 987.5, "section_id": None,
        "branching": {"BRANCHED": 1}, "visible_if": {"==": ["VISIBLEIF", 1]}, "config": None,
        "scoring": {"accepted_answers": ["ACCEPTED"], "feedback": "FEEDBACK", "points": [987.5], "mode": "GRADING"},
        "tags": ["TAGGED"], **more,
    }


RULE = {"==": ["REQUIREDIF", 1]}
SNAPSHOT = {
    "type": "exam", "scoring": {"pass": "SCORESECRET"},
    # the second section is asked first
    "sections": [{"id": 1, "title": "B", "order": 2}, {"id": 2, "title": "A", "order": 1}],
    "fields": [
        question(1, "last", "text", section_id=1, config={
            "required_if": RULE, "validation": {"kind": "regex", "op": "matches", "value": "PATTERN"},
        }),
        question(2, "leave", "single_choice", section_id=2, options=["Sick", "Paid"], config={
            "allow_other": True, "required_if": RULE, "option_images": [{"file_id": 5, "alt": "ALTTEXT"}, None],
        }),
        question(3, "intro", "paragraph", section_id=2),
        question(4, "grid", "choice_grid", section_id=2, config={
            "rows": ["May", "June"], "columns": ["Yes", "No"], "required_if": RULE,
            # written by hand, around the schema
            "right_answer": "ANSWERKEY", "accepted_answers": ["ACCEPTED"], "feedback": "FEEDBACK",
            "points": 987.5, "grading": "GRADING", "visible_if": "VISIBLEIF",
        }),
        question(5, "proof", "file", section_id=2, options=["max_mb=5"], config={"max_mb": 5, "max_files": 5}),
        question(6, "pick", "lookup", section_id=2, config={"source": "list", "list_id": 30}),
        question(7, "broken", "choice_grid", section_id=2, config={"rows": [{"answer": "ANSWERKEY"}], "columns": ["1", "2"]}),
        question(8, None, "text", section_id=2),  # no rule can read it
    ],
}


@pytest.fixture
def form(monkeypatch):
    row = SimpleNamespace(
        id=7, name="Leave", type="exam", is_active=True, submitter_type=["employee"], snapshot=copy.deepcopy(SNAPSHOT),
        settings={"hidden_fields": [{"key": "region", "label": "Region"}, {"key": "code"}],
                  "confirmation_message": "SETTINGSECRET"},
    )
    asked = []

    def published(db, form_ids, organisation_id):
        asked.append((form_ids, organisation_id))
        return {7: row} if (organisation_id, form_ids) == (MINE, [7]) else {}

    monkeypatch.setattr(forms_repo, "published_snapshots", published)
    row.asked = asked
    return row


def test_the_questions_in_the_order_asked_and_the_hidden_fields(client, form):
    res = client.get("/workflows/form-fields/7", headers=READER)
    assert res.status_code == 200, res.text
    body = res.json()
    assert {k: v for k, v in body.items() if k != "questions"} == {
        "form_id": 7, "name": "Leave",
        "hidden_fields": [{"key": "region", "label": "Region"}, {"key": "code", "label": None}],
    }
    assert body["questions"] == [
        {"key": "leave", "question": "leave?", "type": "single_choice", "options": ["Sick", "Paid"],
         "config": {"allow_other": True}},
        # its config has keys the type doesn't know, and only those are gone
        {"key": "grid", "question": "grid?", "type": "choice_grid", "options": None,
         "config": {"rows": ["May", "June"], "columns": ["Yes", "No"]}},
        {"key": "proof", "question": "proof?", "type": "file", "options": None, "config": None},
        {"key": "pick", "question": "pick?", "type": "lookup", "options": None, "config": {"source": "list"}},
        # one that doesn't fit isn't shown at all
        {"key": "broken", "question": "broken?", "type": "choice_grid", "options": None, "config": None},
        {"key": "last", "question": "last?", "type": "text", "options": None, "config": None},
    ]
    assert form.asked == [([7], MINE)]


def test_nothing_else_of_the_form_is_in_it(client, form):
    text = client.get("/workflows/form-fields/7", headers=READER).text
    assert [secret for secret in HIDDEN if secret in text] == []
    names = {"right_answer", "scoring", "score_weight", "points", "accepted_answers", "feedback", "grading",
             "required_if", "visible_if", "branching", "validation", "help_text", "tags", "list_id", "option_images"}
    assert [name for name in names if f'"{name}"' in text] == []
    # the secrets really were in the form
    assert [s for s in HIDDEN if s not in f"{form.snapshot}{form.settings}"] == []


def test_only_known_keys_of_a_question_are_ever_sent(client, form):
    """Whatever the type, and whatever is added to a question later."""
    allowed = {"key", "question", "type", "options", "config"}
    assert allowed < set(SNAPSHOT_FIELD_ATTRS)
    configs = {"rows": ["r"], "columns": ["a", "b"], "required_if": RULE, "max_mb": 5, "right_answer": "ANSWERKEY"}
    form.snapshot["fields"] = [
        question(i, f"k{i}", type, section_id=2, config=dict(configs)) for i, type in enumerate(QUESTION_CONFIG_SCHEMAS)
    ]
    for q in client.get("/workflows/form-fields/7", headers=READER).json()["questions"]:
        assert set(q) == allowed
        assert not {"required_if", "right_answer", "max_mb", "image", "validation"} & set(q["config"] or {}), q


@pytest.mark.parametrize("form_id, headers", [
    (8, READER),  # not there, not published or archived: the query has none of them
    (7, employee_token(organisation_id=OTHER, permissions=["workflows:read", "forms:read"])), (7, employee_token(organisation_id=OTHER, permissions=["workflows:read"], is_admin=True)),
])
def test_a_form_that_is_not_there(client, form, form_id, headers):
    res = client.get(f"/workflows/form-fields/{form_id}", headers=headers)
    assert (res.status_code, res.json()["error"]) == (404, "forms.not_found")
    assert "Leave" not in res.text


def test_the_form_s_questions_are_for_who_may_read_every_form(client, form):
    """The same refusal for a form that is there and one that isn't, before anything is read."""
    for headers in (WATCHER, caller("workflows:update", "workflows:publish"), caller("kiosks:update"), OTHER_ADMIN):
        for form_id in (7, 999):
            res = client.get(f"/workflows/form-fields/{form_id}", headers=headers)
            assert (res.status_code, res.json()["error"]) == (403, "auth.permissions_any")
    assert form.asked == []
    lookup = client.get("/lookups/forms", headers=WATCHER)
    assert (lookup.status_code, lookup.json()["error"]) == (403, "auth.permissions_any")
    for permission in ("forms:read", "forms:update", "submissions:read"):
        assert client.get("/workflows/form-fields/7", headers=caller(permission)).status_code == 200


def test_the_form_s_questions_need_workflows_read(client, form):
    for permissions in ([], ["workflows:update"], ["forms:read"]):
        headers = employee_token(organisation_id=MINE, permissions=permissions)
        assert client.get("/workflows/form-fields/7", headers=headers).status_code == 403
    assert client.get("/workflows/form-fields/7").status_code == 401
    assert form.asked == []


# --- who published it ----------------------------------------------------------------


def test_versions_say_who_published_them_in_one_query(client, store, made, names):  # noqa: F811
    assert publish(client, made).status_code == 200
    first = store.versions[0]
    for number, by in ((2, 6), (3, None), (4, 13)):  # deleted since, and somebody of another organisation
        store.versions.append(SimpleNamespace(**{
            "id": number, "workflow_id": 1, "number": number, "document": first.document,
            "published_at": first.published_at, "published_by": by,
        }))
    names.clear()
    res = client.get("/workflows/1/versions", headers=READER)
    assert [(v["number"], v["published_by_name"]) for v in res.json()] == [
        (4, None), (3, None), (2, "Sam Head"), (1, "Ada Admin"),
    ]
    assert names == [("employees", {1, 6, 13}, MINE)] and "Their" not in res.text
    one = client.get("/workflows/1/versions/2", headers=READER).json()
    assert (one["published_by_name"], one["document"]) == ("Sam Head", first.document)
    assert client.get("/workflows/1/versions/4", headers=READER).json()["published_by_name"] is None
