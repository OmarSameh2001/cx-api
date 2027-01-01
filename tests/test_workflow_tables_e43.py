"""E4.3: what workflows do with data tables (modules/workflows/tables.py): each
action, one row for each step of a run, what later rules read, which responses
are in a row and what erasing one takes out, who may publish it, and who a
message leaves out. The engine runs for real, on workflow_world.py."""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

import db as database
from common.errors import AppError
from modules.audit.model import AuditEvent
from modules.auth.dto import EmployeePrincipal
from modules.data_tables import repository as rows_repo
from modules.data_tables import service as data_tables
from modules.data_tables.dto import TableUpdate
from modules.data_tables.model import DataTable, DataTableRow
from modules.files import service as files
from modules.forms import repository as forms_repo
from modules.forms import service as forms_service
from modules.retention import repository as retention_repo
from modules.retention import service as retention
from modules.submissions import service as submissions_service
from modules.workflows import checks, context, repository, table_erasure, table_repository, table_use, tables
from modules.workflows import service as workflows_service
from modules.workflows.document import WorkflowDocument
from modules.workflows.model import WorkflowSource, WorkflowTableRow
from tests.conftest import make_form
from tests.test_form_steps_e41 import COVER, begun, desk, send  # noqa: F401  (a fixture)
from tests.test_workflow_tasks_e35 import (  # noqa: F401
    KEY, R, approval, call, decide, make_anonymous, office, someone, tasks,
)
from tests.workflow_world import ORG, OTHER, SECRET, document, node, straight, tell, world  # noqa: F401  (a fixture)

LEAVES, STAFF, THEIRS = 1, 2, 3
READER, WRITER = 61, 62
LEAVE_COLUMNS = [
    {"key": "who", "type": "text", "required": True},
    {"key": "days", "type": "number"}, {"key": "ok", "type": "boolean"}, {"key": "day", "type": "date"},
    {"key": "at", "type": "datetime"}, {"key": "cover", "type": "text"},
    {"key": "person", "type": "link", "table_id": STAFF},
]
STAFF_COLUMNS = [{"key": "name", "type": "text", "required": True}, {"key": "phone", "type": "text"},
                 {"key": "days", "type": "number"}]


def q(key):
    return {"var": f"q.{key}"}


def act(id, kind, table=LEAVES, **config):
    return node(id, "action", run={"action": f"table.{kind}_row", "table_id": table, **config})


def match(column, value):
    return {"match": {"column": column, "value": value}}


def insert(id="add", table=LEAVES, **values):
    return act(id, "insert", table, values=values or {"who": q("why"), "days": q("days")})


@pytest.fixture
def grid(desk, monkeypatch):  # noqa: F811
    """Tables 1 Leaves, which links to 2 Staff, and the other organisation's 3."""
    def rows_with(db, table_id, organisation_id, key, wanted, *, lock=False, limit=None):
        rows = db.scalars(select(DataTableRow).where(
            DataTableRow.table_id == table_id, DataTableRow.organisation_id == organisation_id,
        ).order_by(DataTableRow.id).execution_options(populate_existing=lock))
        return [r for r in rows if (r.id if key == "id" else r.data.get(key)) in wanted][:limit]

    def linking(db, table_id, organisation_id):
        found = {
            t.id: [c["key"] for c in t.definition["columns"] if c.get("table_id") == table_id]
            for t in db.scalars(select(DataTable).where(DataTable.organisation_id == organisation_id))
        }
        return {i: keys for i, keys in found.items() if keys}

    monkeypatch.setattr(rows_repo, "rows_with", rows_with)
    monkeypatch.setattr(rows_repo, "linking_columns", linking)
    monkeypatch.setattr(tables, "_now", lambda: desk.now)
    with desk.engine.begin() as connection:
        connection.exec_driver_sql("ALTER TABLE submissions ADD COLUMN anonymised_at DATETIME")
    for id, name, organisation_id, columns in (
        (LEAVES, "Leaves", ORG, LEAVE_COLUMNS), (STAFF, "Staff", ORG, STAFF_COLUMNS), (THEIRS, "Theirs", OTHER, STAFF_COLUMNS),
    ):
        desk.add([DataTable(id=id, name=name, organisation_id=organisation_id, definition={
            "schema": "table/1.0", "columns": [{"required": False, "label": "", **c} for c in columns],
            "access": {"read": [READER], "write": [WRITER]},
        })])
    return desk


def put(world, table=STAFF, organisation_id=ORG, **data):  # noqa: F811
    """A row that a person added."""
    with database.SystemSession() as db:
        row = DataTableRow(organisation_id=organisation_id, table_id=table, data=data, created_by=9, updated_by=9)
        db.add(row)
        db.commit()
        return row.id


def held(world, table=LEAVES):  # noqa: F811
    return [r.data for r in world.rows(DataTableRow) if r.table_id == table]


def another(world, id, days="5", **more):  # noqa: F811
    world.respond(id, days, **more)
    with world.engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM submissions WHERE id = ?", (id,))
        connection.exec_driver_sql("INSERT INTO submissions (id, form_id, organisation_id, subject_employee_id) "
                                   "VALUES (?, 7, 10, ?)", (id, more.get("subject_employee_id")))


def start(world, doc=None, *, submission=500):  # noqa: F811
    if doc is not None:
        world.publish(doc)
    world.event(submission=submission, id=submission)
    world.run()


def erase(world, *ids):  # noqa: F811
    with database.organisation_session(ORG) as db:
        table_erasure.erase(db, organisation_id=ORG, submission_ids=ids)
        db.commit()


def sources(world):  # noqa: F811
    return sorted((s.name or "", s.submission_id) for s in world.rows(WorkflowSource) if s.table_row_id)


def employee(*permissions, role=None, organisation_id=ORG, id=2):
    return EmployeePrincipal(
        id=id, organisation_id=organisation_id, role_id=role, permissions=list(permissions), email="a@b.c",
        unit_id=40, jti="x", is_active=True, first_name="A", last_name="B",
    )


MANAGER = employee("data_tables:read", "data_tables:update")


# --- the actions ---


def test_an_insert_writes_what_its_rules_give(grid):
    start(grid, straight(insert(who=q("why"), days=q("days"), ok={">": [q("days"), 3]}, day="2027-01-05",
                                at="2027-01-05T10:00:00+03:00", cover="")))
    assert grid.instance.status == "completed"
    [row] = grid.rows(DataTableRow)
    assert row.data == {"who": SECRET, "days": 5, "ok": True, "day": "2027-01-05", "at": "2027-01-05T07:00:00.000000Z"}
    assert (row.organisation_id, row.table_id, row.created_by, row.updated_by) == (ORG, LEAVES, None, None)
    [kept] = grid.rows(WorkflowTableRow)
    assert (kept.instance_id, kept.node_id, kept.row_id, kept.created, kept.step_number, kept.is_current) == (
        grid.instance.id, "add", row.id, True, 1, True)


def test_the_log_has_no_value_and_no_row(grid):
    start(grid, straight(insert()))
    [step, _] = grid.log("workflow.step")
    assert step.data["table_id"] == LEAVES and step.data["result"] == "created"
    assert step.data["columns"] == ["days", "who"] and "row_id" not in step.data
    assert SECRET not in str(grid.rows_of("audit_events")) and SECRET not in str(grid.rows_of("workflow_table_rows"))


@pytest.mark.parametrize("kind, staff", [("update", [{"name": "Sara", "phone": "5"}]), ("upsert", [{"name": "Sara", "phone": "5"}])])
def test_one_that_matches_is_changed(grid, kind, staff):
    id = put(grid, name="Sara", phone="1")
    start(grid, straight(act("w", kind, STAFF, **match("name", "Sara"), values={"phone": q("days")})))
    assert held(grid, STAFF) == staff
    [row] = grid.rows(DataTableRow)
    assert (row.id, row.created_by, row.updated_by) == (id, 9, None)


def test_no_match(grid):
    steps = [
        act("up", "update", STAFF, **match("name", "Nobody"), values={"phone": "1"}),
        act("find", "find", STAFF, **match("name", "Nobody")),
        act("add", "upsert", STAFF, **match("name", "Nobody"), values={"phone": "2"}),
        tell(params={"title": {"var": "rows.up.phone"}, "body": {"var": "rows.find.phone"}}),
    ]
    start(grid, straight(*steps))
    assert grid.instance.status == "completed" and held(grid, STAFF) == [{"name": "Nobody", "phone": "2"}]
    assert [e.data.get("result") for e in grid.log("workflow.step")][:3] == ["none", "none", "created"]
    assert (grid.told[-1].params["title"], grid.told[-1].params["body"]) == ("", "")


@pytest.mark.parametrize("kind", ["update", "upsert", "find"])
def test_several_matches_stop_it(grid, kind):
    put(grid, name="Sara"), put(grid, name="Sara")
    config = {} if kind == "find" else {"values": {"phone": "1"}}
    start(grid, straight(act("w", kind, STAFF, **match("name", "Sara"), **config)))
    assert (grid.instance.status, grid.instance.error) == ("failed", "row_ambiguous")
    assert held(grid, STAFF) == [{"name": "Sara"}] * 2
    assert "Sara" not in str(grid.rows_of("audit_events"))


@pytest.mark.parametrize("step, error", [
    (insert(who=q("why"), days=q("why")), "row_value_invalid"), (insert(who=""), "row_value_missing"),
    (insert(days=1), "row_value_missing"), (insert(who="x", gone=1), "column_missing"),
    (insert(who="x", person=77), "row_link_missing"), (insert(table=99, who="x"), "table_missing"),
    (insert(table=THEIRS, name="x"), "table_missing"),
    (act("w", "upsert", STAFF, **match("name", {"var": "q.none"}), values={"phone": "1"}), "row_value_missing"),
    (act("w", "update", STAFF, **match("gone", 1), values={"phone": "1"}), "column_missing"),
])
def test_what_does_not_fit_stops_it_without_its_value(grid, step, error):
    start(grid, straight(step))
    assert (grid.instance.status, grid.instance.error) == ("failed", error)
    assert grid.rows(DataTableRow) == [] == grid.rows(WorkflowTableRow)
    assert SECRET not in str(grid.rows_of("audit_events"))


def test_a_link_to_another_organisation_s_row_is_none(grid):
    id = put(grid, THEIRS, OTHER, name="Hidden")
    start(grid, straight(insert(who="x", person=id)))
    assert grid.instance.error == "row_link_missing"


def test_another_organisation_s_rows_are_never_matched(grid):
    put(grid, THEIRS, OTHER, name="Sara")
    start(grid, straight(act("w", "find", THEIRS, **match("name", "Sara"))))
    assert grid.instance.error == "table_missing"


# --- what later rules read ---


def test_later_rules_read_the_row_and_the_one_it_links_to(grid):
    sara = put(grid, name="Sara", phone="0100", days=7)
    doc = document(
        act("find", "find", STAFF, **match("name", "Sara")),
        insert(who={"var": "rows.find.name"}, person={"var": "rows.find.id"}, days={"var": "rows.find.days"}),
        node("c", "condition", branches=[{"id": "b", "when": {"and": [
            {"==": [{"var": "rows.add.person.phone"}, "0100"]}, {"==": [{"var": "rows.add.person"}, sara]},
            {"==": [{"var": "rows.add.person.id"}, sara]}, {"==": [{"var": ["rows.add.cover", "none"]}, "none"]},
            {"==": [{"var": ["rows.add.cover.x", "none"]}, "none"]},
        ]}}]),
        tell(params={"title": {"var": "rows.add.person.name"}, "body": {"var": "rows.add.days"}}),
        node("yes", "end"), node("no", "end", outcome=R),
        links=[("t", "next", "find"), ("find", "next", "add"), ("add", "next", "c"), ("c", "b", "tell"),
               ("c", "default", "no"), ("tell", "next", "yes")],
    )
    start(grid, doc)
    assert grid.instance.current_node_id == "yes", grid.instance.error
    assert held(grid) == [{"who": "Sara", "days": 7, "person": sara}]
    assert (grid.told[-1].params["title"], grid.told[-1].params["body"]) == ("Sara", "7")


def test_a_row_is_read_as_it_is_now(grid):
    start(grid, document(insert(), approval(someone(3)), tell(params={"title": {"var": "rows.add.who"}, "body": "x"}),
                         node("d", "end"), links=[("t", "next", "add"), ("add", "next", "ask"), ("ask", "approved", "tell"),
                                                  ("ask", "rejected", "d"), ("tell", "next", "d")]))
    write(grid, grid.rows(DataTableRow)[0].id, {"who": "Changed"})
    decide(grid, 3, tasks(grid)[-1].id)
    grid.run()
    assert grid.told[-1].params["title"] == "Changed"


def write(world, row_id, data, table=LEAVES):  # noqa: F811
    """Somebody changes a row by hand."""
    with database.organisation_session(ORG) as db:
        data_tables.update_row(db, table, row_id, data, MANAGER)


# --- one row for each step of a run ---


def test_a_step_that_died_and_runs_again_has_one_row(grid, monkeypatch):
    from modules.workflows import engine
    from tests.workflow_world import Killed

    grid.publish(straight(insert()))
    grid.event()
    with monkeypatch.context() as broken:
        broken.setattr(engine, "record", lambda *a, **k: (_ for _ in ()).throw(Killed()))
        with pytest.raises(Killed):
            grid.run()
    assert held(grid) == []
    grid.later(minutes=10)
    grid.run()
    assert len(held(grid)) == 1


@pytest.mark.parametrize("step", [
    insert(), act("add", "upsert", **match("who", q("why")), values={"days": q("days")}),
    act("add", "upsert", **match("days", q("days")), values={"who": q("why")}),
])
def test_taken_again_with_another_answer_it_changes_the_same_row(grid, step):
    """As after an admin's retry: the run stands at the same step again."""
    start(grid, straight(step))
    grid.submission.answers = {"1": "8", "2": "Changed"}
    grid.change(status="running", current_node_id="add", finished_at=None, outcome=None)
    grid.run()
    assert held(grid) == [{"who": "Changed", "days": 8}] and len(grid.rows(WorkflowTableRow)) == 1


def test_a_loop_has_one_row(grid):
    doc = document(
        insert(), node("c", "condition", branches=[{"id": "again", "when": {"<": [{"var": "submission.attempt_number"}, 9]}}]),
        node("d", "end"),
        links=[("t", "next", "add"), ("add", "next", "c"), ("c", "again", "add", 3), ("c", "default", "d")],
    )
    start(grid, doc)
    assert grid.steps().count("add") == 4 and len(held(grid)) == 1
    assert sources(grid) == [("", 500), ("days", 500), ("who", 500)]


def returned(grid, doc):
    """3 sends the response back, and its sender sends it again with 30 days."""
    if doc is not None:
        start(grid, doc)
    decide(grid, 3, tasks(grid)[-1].id, R)
    grid.run()
    assert tasks(grid)[-1].kind == "revision"
    answered = call(grid, 2, "POST", f"/{tasks(grid)[-1].id}/resubmit",
                    {"answers": {"1": "30", "2": "Again"}, "decision_key": KEY})
    assert answered.status_code == 200, answered.text


def back(*before):
    """trigger -> these -> an approval that sends it back."""
    names = ["t", *(n["id"] for n in before), "ask"]
    return document(*before, approval(someone(3), on_reject="return"), node("d", "end"),
                    links=[*((a, "next", b) for a, b in zip(names, names[1:])), ("ask", "approved", "d")])


@pytest.fixture
def editable(monkeypatch):
    monkeypatch.setattr("modules.submissions.service.check_lookup_answers", lambda *a, **k: None)


def test_sent_back_and_sent_again_it_changes_the_row(grid, editable):
    returned(grid, back(insert()))
    grid.run()
    assert held(grid) == [{"who": "Again", "days": 30}] and grid.instance.status == "waiting"


def test_starting_over_forgets_what_was_read_but_not_what_was_made(grid, editable):
    put(grid, name="5")
    returned(grid, back(act("find", "find", STAFF, **match("name", {"lower": [q("why")]})), insert()))
    grid.executor("action", lambda step: pytest.fail("not yet"))
    with pytest.raises(BaseException):
        grid.run()
    assert [(r.node_id, r.is_current, r.created) for r in grid.rows(WorkflowTableRow)] == [("add", False, True)]


def test_a_sub_workflow_started_again_finds_its_row(grid, editable):
    below = document(insert(who={"var": "fields.who"}), node("d", "end"), links=[("t", "next", "add"), ("add", "next", "d")],
                     events=(), form_id=None, fields={})
    grid.publish(below, id=2)
    once_more = back(node("sub", "sub_workflow", workflow_id=2, inputs={"who": q("why")}))
    start(grid, once_more)
    grid.run()  # the child
    grid.run()  # its parent again
    returned(grid, None)
    grid.run()
    grid.run()
    assert len(grid.instances) == 3 and held(grid) == [{"who": "Again"}]
    [kept] = grid.rows(WorkflowTableRow)
    assert (kept.root_id, kept.path, kept.instance_id) == (1, "sub.add", 3)


def test_a_row_somebody_deleted_is_made_again(grid):
    start(grid, straight(insert()))
    with grid.engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM data_table_rows")
    assert grid.rows(WorkflowTableRow) == []
    grid.change(status="running", current_node_id="add")
    grid.run()
    assert len(held(grid)) == 1


# --- erasing ---


def test_the_row_it_made_goes_and_links_to_it_are_emptied(grid):
    start(grid, straight(insert("staff", STAFF, name=q("why"))))
    [row] = grid.rows(DataTableRow)
    other = put(grid, LEAVES, who="Boss", person=row.id)
    erase(grid, 500)
    assert [(r.id, r.data) for r in grid.rows(DataTableRow)] == [(other, {"who": "Boss"})]
    assert grid.rows(WorkflowTableRow) == [] == grid.rows(WorkflowSource)
    [entry] = [e for e in grid.rows(AuditEvent) if e.action == "data_table.rows_erased"]
    assert entry.data == {"title": "Staff", "deleted": 1, "emptied": 0} and entry.organisation_id == ORG


def test_in_a_row_it_changed_its_columns_are_emptied(grid):
    put(grid, name="Sara", phone="1", days=1)
    start(grid, straight(act("w", "update", STAFF, **match("name", "Sara"), values={"phone": q("why")})))
    erase(grid, 500)
    assert held(grid, STAFF) == [{"name": "Sara", "days": 1}]


def test_what_somebody_wrote_over_since_stays(grid):
    id = put(grid, name="Sara")
    start(grid, straight(act("w", "update", STAFF, **match("name", "Sara"), values={"phone": q("why"), "days": q("days")})))
    write(grid, id, {"phone": "0100", "days": 5}, STAFF)  # the same number is no change
    erase(grid, 500)
    assert held(grid, STAFF) == [{"name": "Sara", "phone": "0100"}]


def test_what_a_later_response_wrote_over_is_that_one_s(grid):
    put(grid, name="Sara")
    another(grid, 501, "9")
    grid.publish(straight(act("w", "update", STAFF, **match("name", "Sara"), values={"days": q("days")})))
    start(grid)
    start(grid, submission=501)
    erase(grid, 500)
    assert held(grid, STAFF) == [{"name": "Sara", "days": 9}]
    erase(grid, 501)
    assert held(grid, STAFF) == [{"name": "Sara"}]


def test_answers_read_from_a_row_go_with_the_response_they_came_from(grid):
    start(grid, straight(act("add", "upsert", STAFF, **match("name", "Sara"), values={"phone": q("why")})))
    another(grid, 501, "9")
    grid.publish(straight(
        act("find", "find", STAFF, **match("name", "Sara")),
        insert(who="x", cover={"var": "rows.find.phone"}, person={"var": "rows.find.id"}, days=q("days")),
        insert("second", who="y", cover={"var": "rows.add.person.phone"}),
    ), id=2)
    grid.retire(1)
    start(grid, submission=501)
    assert [r["cover"] for r in held(grid)] == [SECRET] * 2
    erase(grid, 500)
    assert held(grid) == [{"who": "x", "days": 9}, {"who": "y"}] and held(grid, STAFF) == []


def asked(grid, *then):
    """Response 800 is what 3 sent in the form step of response 500."""
    names = ["t", "fill", *(n["id"] for n in then), "d"]
    grid.publish(document(node("fill", "form", form_id=8, assignee=someone(3)), *then, node("d", "end"),
                          links=[(a, "next", b) for a, b in zip(names, names[1:])]))
    grid.event()
    grid.run()
    send(grid, begun(grid, 3, tasks(grid)[0]))
    grid.run()


def test_a_form_step_s_answer_goes_without_the_row(grid):
    asked(grid, insert(who="x", cover={"var": "forms.fill.cover"}))
    assert held(grid) == [{"who": "x", "cover": COVER}]
    assert ("cover", 800) in sources(grid) and ("who", 800) not in sources(grid)
    erase(grid, 800)
    assert held(grid) == [{"who": "x"}]
    erase(grid, 500)
    assert held(grid) == []


def test_an_other_answer_reads_as_it_was_written(grid):
    grid.publish(document(node("fill", "form", form_id=8, assignee=someone(3)),
                          insert(who={"var": "forms.fill.how"}), node("d", "end"),
                          links=[("t", "next", "fill"), ("fill", "next", "add"), ("add", "next", "d")]))
    grid.event()
    grid.run()
    send(grid, begun(grid, 3, tasks(grid)[0]), **{"12": "By pigeon"})
    grid.run()
    assert held(grid) == [{"who": "By pigeon"}]


def with_sub(grid, *below):
    grid.publish(document(*below, node("d", "end"), events=(), form_id=None, fields={}, links=[
        (a, "next", b) for a, b in zip(["t", *(n["id"] for n in below)], [*(n["id"] for n in below), "d"])]), id=2)
    asked(grid, node("sub", "sub_workflow", workflow_id=2, inputs={"c": {"var": "forms.fill.cover"}, "why": q("why")}))


def test_what_another_workflow_gave_it_goes_too(grid):
    with_sub(grid, insert(who={"var": "fields.why"}, cover={"var": "fields.c"}))
    grid.run()
    assert held(grid) == [{"who": SECRET, "cover": COVER}] and ("cover", 800) in sources(grid)
    erase(grid, 800)
    assert held(grid) == [{"who": SECRET}] and grid.instances[1].fields == {"why": SECRET}


def test_a_field_whose_response_is_gone_writes_nothing(grid):
    with_sub(grid, approval(someone(3)), insert(who="x", cover={"var": "fields.c"}))
    with grid.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE submissions SET anonymised_at = '2026-12-25' WHERE id = 800")
    grid.run()
    assert grid.instances[1].fields["c"] == COVER
    grid.change(2, current_node_id="add", status="running", round=None)
    grid.run()
    assert held(grid) == [{"who": "x"}]


def test_an_anonymised_response_writes_no_more(grid):
    grid.publish(straight(insert()))
    grid.event()
    grid.submission.anonymised_at = grid.now
    grid.run()
    assert grid.instance.status == "completed" and held(grid) == []


def test_erasing_changes_nothing_of_another_organisation(grid):
    start(grid, straight(insert()))
    with database.organisation_session(OTHER) as db:
        table_erasure.erase(db, organisation_id=OTHER, submission_ids=[500])
        db.commit()
    assert len(held(grid)) == 1


@pytest.mark.parametrize("action", ["delete", "anonymise"])
def test_retention_and_erasing_a_customer_take_it_out_first(grid, monkeypatch, action):
    """Both go through _process."""
    start(grid, straight(insert()))
    order = []
    monkeypatch.setattr(files, "delete_attached", lambda *a, **k: None)
    monkeypatch.setattr(retention_repo, "customer_ids_of", lambda *a, **k: set())
    monkeypatch.setattr(retention_repo, "load_submissions", lambda *a, **k: [grid.submission])
    monkeypatch.setattr(retention_repo, "delete_values", lambda *a, **k: 0)
    monkeypatch.setattr(retention_repo, "delete_workflow_messages", lambda *a, **k: None)
    monkeypatch.setattr(retention_repo, "set_choice_value", lambda *a, **k: None)
    for name in ("delete_submissions", "clear_workflow_data"):
        monkeypatch.setattr(
            retention_repo, name, lambda db, **k: order.append([r.data for r in db.scalars(select(DataTableRow))]) or 0)
    with database.organisation_session(ORG) as db:
        retention._process(db, ORG, [500], action, retention.RetentionRunResult())
        db.commit()
    assert order == [[]] and held(grid) == []  # gone by the time the workflows, which say what was written, are


def test_deleting_a_response_or_a_form_asks_first(grid, monkeypatch):
    asked_for, done = [], []
    monkeypatch.setattr(table_erasure, "erase", lambda db, **k: asked_for.append(k))
    monkeypatch.setattr(files, "delete_attached", lambda *a, **k: None)
    monkeypatch.setattr(files, "delete_for_form", lambda *a, **k: None)
    monkeypatch.setattr(submissions_service, "_load", lambda db, id, principal: grid.submission)
    monkeypatch.setattr(submissions_service, "_ensure_owner", lambda *a: None)
    monkeypatch.setattr("modules.submissions.repository.delete_submission", lambda db, s: done.append(len(asked_for)))
    grid.submission.status = "in_progress"
    submissions_service.delete_submission(None, submission_id=500, principal=None)
    monkeypatch.setattr(forms_service, "_ensure_creator_can_delete", lambda *a: None)
    monkeypatch.setattr(forms_service, "get_form", lambda *a, **k: grid.form)
    monkeypatch.setattr(forms_repo, "form_has_submissions", lambda *a: False)
    monkeypatch.setattr(table_repository, "submissions_in_tables", lambda db, form, org: [500] if (form, org) == (7, ORG) else [])
    monkeypatch.setattr(forms_repo, "delete_form", lambda db, form: done.append(len(asked_for)) or True)
    monkeypatch.setattr("modules.audit.service.record_deleted", lambda *a, **k: None)
    forms_service.delete_form(None, form_id=7, employee=SimpleNamespace(organisation_id=ORG, id=grid.form.created_by))
    assert asked_for == [{"organisation_id": ORG, "submission_ids": [500]}] * 2 and done == [1, 2]


# --- anonymous responses ---


def test_a_row_from_an_anonymous_response_has_only_the_day(grid):
    make_anonymous(grid)
    put(grid, name="Sara")
    grid.submission.user_id = grid.submission.employee = None
    start(grid, straight(insert(), act("w", "update", STAFF, **match("name", "Sara"), values={"days": 1})))
    day = datetime(grid.now.year, grid.now.month, grid.now.day)
    staff, leave = sorted(grid.rows(DataTableRow), key=lambda r: -r.table_id)
    assert (leave.created_at, leave.updated_at, leave.created_by, leave.updated_by) == (day, day, None, None)
    assert (staff.updated_at, staff.updated_by) == (day, None)
    # the same day again isn't taken for no change, which would put the time there
    grid.submission.answers = {"1": "8", "2": "Changed"}
    grid.change(status="running", current_node_id="add")
    grid.run()
    [row] = [r for r in grid.rows(DataTableRow) if r.table_id == LEAVES]
    assert (row.data["days"], row.updated_at) == (8, day)


def test_a_form_whose_responses_are_in_a_table_stays_as_it_is(grid):
    def tied(form_id=7, organisation_id=ORG):
        with database.organisation_session(ORG) as db:
            return table_repository.is_form_in_tables(db, form_id, organisation_id)

    put(grid, name="Sara")
    start(grid, straight(act("find", "find", STAFF, **match("name", "Sara"))))
    assert not tied()  # only looked up
    another(grid, 501)
    grid.publish(straight(insert()), id=2)
    start(grid, submission=501)
    assert tied() and not tied(8) and not tied(organisation_id=OTHER)
    with database.organisation_session(ORG) as db, pytest.raises(AppError) as refused:
        forms_service._ensure_may_be_anonymous(db, make_form(id=7, type="questionnaire", settings={}), "questionnaire",
                                               {"anonymous": True})
    assert refused.value.code == "forms.anonymous_after_table_rows"
    erase(grid, 500, 501)
    assert not tied()


# --- who is told ---


HR = {"kind": "role", "role_id": 8, "unit_id": 40}  # 6 and 7


def test_a_message_about_a_row_misses_who_its_responses_are_about(grid):
    another(grid, 501, subject_employee_id=6)
    start(grid, straight(act("add", "upsert", STAFF, **match("name", "Sara"), values={"phone": q("why")})), submission=501)
    grid.retire(1)
    quoting = tell(HR, params={"title": {"var": "rows.find.phone"}, "body": "x"})
    grid.publish(straight(act("find", "find", STAFF, **match("name", "Sara")), quoting, tell(HR, id="plain")), id=2)
    start(grid)
    assert [n.recipient_id for n in grid.told] == [7, 6, 7] and grid.told[0].params["title"] == SECRET


def test_also_when_another_workflow_passed_it_on(grid):
    another(grid, 501, subject_employee_id=6)
    start(grid, straight(act("add", "upsert", STAFF, **match("name", "Sara"), values={"phone": q("why")})), submission=501)
    grid.retire(1)
    grid.publish(document(tell(HR, params={"title": {"var": "fields.p"}, "body": "x"}), node("d", "end"), events=(),
                          form_id=None, fields={}, links=[("t", "next", "tell"), ("tell", "next", "d")]), id=2)
    grid.publish(straight(act("find", "find", STAFF, **match("name", "Sara")),
                          node("sub", "sub_workflow", workflow_id=2, inputs={"p": {"var": "rows.find.phone"}})), id=3)
    start(grid)
    grid.run()
    assert [n.recipient_id for n in grid.told] == [7]


# --- before publishing ---


def found(grid, doc, publisher=MANAGER):
    with database.organisation_session(ORG) as db:
        issues = checks.check(db, WorkflowDocument.model_validate(doc), organisation_id=ORG, workflow_id=1, publisher=publisher)
    return [(i.code.removeprefix("workflow_checks."), i.node_id, i.field) for i in issues]


@pytest.fixture
def form(grid, monkeypatch):
    """Form 7 as the checks see it."""
    asks = [("days", "number", None), ("why", "long_text", None), ("day", "date", None),
            ("moment", "date", {"include_time": True}), ("yes", "boolean", None), ("many", "multi_choice", None)]
    row = SimpleNamespace(id=7, name="Leave", type="questionnaire", is_active=True, submitter_type=["employee"],
                          settings={}, snapshot={"fields": [{"key": k, "type": t, "config": c} for k, t, c in asks]})
    monkeypatch.setattr(forms_repo, "published_snapshots", lambda db, ids, org: {7: row} if 7 in ids else {})
    return grid


def checked(grid, *steps, publisher=MANAGER):
    return found(grid, {**straight(*steps)}, publisher)


def test_one_that_is_complete_passes(form):
    assert checked(
        form, act("find", "find", STAFF, **match("name", q("why"))),
        insert(who=q("many"), days=q("days"), ok=q("yes"), day=q("day"), person={"var": "rows.find.id"}, at="2027-01-01T00:00:00Z"),
        act("up", "update", **match("id", {"var": "rows.add.id"}), values={"cover": {"var": "rows.add.person.phone"}, "days": ""}),
        act("more", "upsert", **match("who", "x"), values={"days": {"var": "rows.find.days"}}),
    ) == []


@pytest.mark.parametrize("step, code, field", [
    (act("w", "insert", None, values={"who": "x"}), "table_missing", "run.table_id"),
    (act("w", "insert", 99, values={"who": "x"}), "table_not_found", "run.table_id"),
    (act("w", "insert", THEIRS, values={"name": "x"}), "table_not_found", "run.table_id"),
    (act("w", "update", **match("who", "x")), "values_missing", "run.values"),
    (act("w", "find"), "match_missing", "run.match.column"),
    (act("w", "find", match={"column": "who"}), "value_missing", "run.match.value"),
    (act("w", "insert", values={"who": "x", "days": None}), "value_missing", "run.values.days"),
    (act("w", "insert", values={"who": "x", "gone": 1}), "column_not_found", "run.values.gone"),
    (act("w", "find", **match("gone", 1)), "column_not_found", "run.match.column"),
    (act("w", "upsert", STAFF, **match("id", {"var": "fields.days"}), values={"name": "x"}), "column_not_found", "run.match.column"),
    (act("w", "insert", values={"days": 1}), "column_required", "run.values.who"),
    (act("w", "insert", values={"who": "x", "days": q("why")}), "column_not_number", "run.values.days"),
    (act("w", "insert", values={"who": "x", "days": {"var": "fields.why"}}), "column_not_number", "run.values.days"),
    (act("w", "insert", values={"who": "x", "ok": q("days")}), "column_not_boolean", "run.values.ok"),
    (act("w", "insert", values={"who": "x", "day": "soon"}), "column_not_date", "run.values.day"),
    (act("w", "insert", values={"who": "x", "day": q("moment")}), "column_not_date", "run.values.day"),
    (act("w", "insert", values={"who": "x", "at": q("day")}), "column_not_datetime", "run.values.at"),
    # a number somebody types is no row's id: they could name any row
    (act("w", "insert", values={"who": "x", "person": q("days")}), "column_not_link", "run.values.person"),
    (act("w", "find", **match("id", q("days"))), "column_not_link", "run.match.value"),
    (act("w", "insert", values={"who": {"var": "rows.nope.who"}}), "rule_unknown_table_step", "run.values.who"),
    (act("w", "insert", values={"who": {"var": "rows.w.who"}}), "rule_later_row", "run.values.who"),
])
def test_what_is_missing_or_wrong(form, step, code, field):
    assert checked(form, step) == [(code, "w", f"config.{field}")]


@pytest.mark.parametrize("path", ["rows.add.gone", "rows.add.who.name", "rows.add.person.gone", "rows.add.id.name"])
def test_a_column_that_is_not_there(form, path):
    assert checked(form, insert(who="x"), tell(params={"title": {"var": path}, "body": "x"})) == [
        ("rule_unknown_column", "tell", "config.params.title")]


def test_the_trigger_reads_no_row(form):
    doc = straight(insert(who="x"))
    doc["nodes"][0]["config"]["filter"] = {"==": [{"var": "rows.add.who"}, "x"]}
    assert found(form, doc) == [("rule_too_early", "t", "config.filter")]


def test_who_may_publish_it(form):
    steps = [act("find", "find", STAFF, **match("name", "Sara")), insert(who="x")]
    role = lambda id: employee("workflows:publish", "data_tables:read", role=id)  # noqa: E731
    assert checked(form, *steps, publisher=role(WRITER)) == []
    assert checked(form, *steps, publisher=role(READER)) == [("table_write_denied", "add", "config.run.table_id")]
    # one they can't see reads as one that isn't there
    for nobody in (role(9), role(None), employee("workflows:publish", role=WRITER)):
        assert checked(form, *steps, publisher=nobody) == [
            ("table_not_found", "find", "config.run.table_id"), ("table_not_found", "add", "config.run.table_id")]
    # what runs already goes on, whoever asks what a form's change breaks
    assert checked(form, *steps, publisher=None) == []


def test_a_linked_table_they_may_not_read_reads_as_missing(form):
    with database.SystemSession() as db:
        staff = db.get(DataTable, STAFF)
        staff.definition = {**staff.definition, "access": {"read": [], "write": []}}
        db.commit()
    writer = employee("workflows:publish", "data_tables:read", role=WRITER)
    steps = [insert(who="x", person=1), tell(params={"title": {"var": "rows.add.person.name"}, "body": {"var": "rows.add.person"}})]
    assert checked(form, *steps, publisher=writer) == [
        ("linked_table_not_found", "tell", "config.params.title"), ("linked_table_not_found", "add", "config.run.values.person")]


def test_publishing_and_checking_ask_for_the_caller_and_hold_the_tables(grid, monkeypatch):
    asked_for, locked = [], []
    monkeypatch.setattr(checks, "check", lambda db, document, **k: asked_for.append(k["publisher"]) or [])
    monkeypatch.setattr(rows_repo, "lock_table", lambda db, id, org, shared: locked.append((id, org, shared)))
    grid.publish(straight(insert()))
    with database.SystemSession() as db:
        from modules.workflows.model import Workflow
        db.get(Workflow, 1).draft = straight(insert(who="y"), act("find", "find", STAFF))
        db.commit()
    someone_ = employee("workflows:publish")
    with database.organisation_session(ORG) as db:
        workflows_service.check_workflow(db, 1, someone_, "en")
        row = workflows_service._get(db, 1, someone_)
        workflows_service.publish_workflow(db, 1, someone_, if_match=workflows_service.draft_etag(row), locale="en")
    assert asked_for == [someone_, someone_] and locked == [(LEAVES, ORG, True), (STAFF, ORG, True)]


# --- what a change of a table would touch ---


def users(grid, table):
    with database.organisation_session(ORG) as db:
        return {u.id: u.columns for u in data_tables.column_users(db, table, ORG)}


def test_the_columns_a_workflow_uses(grid):
    grid.publish(straight(
        act("find", "find", **match("who", "x")), act("up", "update", **match("id", 1), values={"days": 1}),
        tell(params={"title": {"var": "rows.find.person.phone"}, "body": {"var": "rows.up.cover"}}),
    ))
    grid.publish(straight(tell()), id=2)
    grid.publish(straight(insert(table=THEIRS, name="x")), id=3, organisation_id=OTHER)
    assert users(grid, LEAVES) == {1: ["cover", "days", "person", "who"]}
    assert users(grid, STAFF) == {1: ["phone"]}  # only through the link
    grid.retire(1)
    assert users(grid, LEAVES) == {}


def test_also_by_a_version_with_an_open_run(grid):
    doc = back(insert(who="x"))
    start(grid, doc)
    grid.publish(straight(insert(who="x", days=1)), number=2)
    assert users(grid, LEAVES) == {1: ["days", "who"]}
    grid.retire(1)
    assert users(grid, LEAVES) == {1: ["who"]}
    grid.change(status="cancelled")
    assert users(grid, LEAVES) == {}


@pytest.mark.parametrize("step, asks", [
    (insert(who="x"), True), (insert(who="x", days=1), False),
    (act("w", "upsert", **match("days", 1), values={"who": "x"}), False),
    (act("w", "update", **match("who", "x"), values={"cover": "y"}), False),
])
def test_a_column_made_required_is_asked_about_too(grid, step, asks, monkeypatch):
    monkeypatch.setattr(rows_repo, "any_row", lambda *a, **k: False)
    monkeypatch.setattr(rows_repo, "add_version", lambda *a, **k: 2)
    monkeypatch.setattr(rows_repo, "list_versions", lambda *a, **k: ([], 1))
    grid.publish(straight(step))
    with database.organisation_session(ORG) as db:
        definition = json.loads(json.dumps(rows_repo.get_table(db, LEAVES, ORG).definition))
        next(c for c in definition["columns"] if c["key"] == "days")["required"] = True
        payload = TableUpdate.model_validate({"definition": definition})
        etag = data_tables._etag(rows_repo.get_table(db, LEAVES, ORG))

        def change(confirm):
            return data_tables.update_table(db, LEAVES, payload, MANAGER, if_match=etag, confirm=confirm)

        if asks:
            with pytest.raises(AppError) as refused:
                change(False)
            assert refused.value.code == "data_tables.used_by_workflows"
        change(asks)


def test_usage_names_workflows_only_to_who_may_read_them(grid):
    grid.publish(straight(insert(who="x")))
    with database.organisation_session(ORG) as db:
        told = data_tables.usage(db, LEAVES, employee("data_tables:read", "data_tables:update", "workflows:read"))
        assert told.model_dump() == {"count": 1, "workflows": [{"id": 1, "name": "W1", "columns": ["who"]}]}
        assert data_tables.usage(db, LEAVES, MANAGER).model_dump() == {"count": 1, "workflows": []}


# --- what the canvas asks for ---


def test_the_fields_a_sub_workflow_takes(grid):
    grid.publish(document(insert(who={"var": "fields.name"}, days={"+": [{"var": "fields.days"}, 1]}), node("d", "end"),
                          links=[("t", "next", "add"), ("add", "next", "d")], events=(), form_id=None, fields={"extra": 1}))
    grid.publish(straight(tell()), id=2, organisation_id=OTHER)
    with database.organisation_session(ORG) as db:
        reader = employee("workflows:read")
        assert workflows_service.get_inputs(db, 1, reader).model_dump() == {
            "workflow_id": 1, "version": 1, "form_id": None, "starts_by_itself": False, "inputs": ["days", "extra", "name"]}
        with pytest.raises(AppError) as hidden:
            workflows_service.get_inputs(db, 2, reader)
        with pytest.raises(AppError) as missing:
            workflows_service.get_inputs(db, 99, reader)
        assert (hidden.value.status_code, hidden.value.code) == (404, "workflows.not_found") == (missing.value.status_code, missing.value.code)
    grid.retire(1)
    with database.organisation_session(ORG) as db, pytest.raises(AppError) as off:
        workflows_service.get_inputs(db, 1, reader)
    assert off.value.code == "workflows.not_live"


def test_the_tables_a_document_names_are_named_to_who_may_read_them(grid):
    with database.organisation_session(ORG) as db:
        ids = {LEAVES, THEIRS, 99}
        assert workflows_service._table_names(db, ids, MANAGER) == {LEAVES: "Leaves"}
        assert workflows_service._table_names(db, ids, employee("workflows:read", role=READER)) == {}


# --- the rest ---


def test_older_documents_read_as_before():
    old = node("a", "action", run={"action": "submission.set_review_status", "status": "approved"})
    for config in (old, node("a", "action"), node("a", "action", run=None)):
        WorkflowDocument.model_validate({"nodes": [config], "edges": []})
    assert table_use.uses({"nodes": [old]}, {}) == {}


def test_every_query_names_the_organisation():
    class Recorder:
        def __init__(self):
            self.sent = []

        def execute(self, stmt):
            self.sent.append(str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})))
            return []

        def scalars(self, stmt):
            return self.execute(stmt)

        def scalar(self, stmt):
            self.execute(stmt)

    db = Recorder()
    for ask in (
        lambda: table_repository.current_rows(db, 1, ORG), lambda: table_repository.made_by(db, 1, "a", 2, ORG),
        lambda: table_repository.forget_found(db, 1, ORG), lambda: table_repository.found_by(db, 1, ORG),
        lambda: table_repository.in_column(db, 1, "a", ORG), lambda: table_repository.in_field(db, 1, "a", ORG),
        lambda: table_repository.are_kept(db, {1}, ORG), lambda: table_repository.subjects_behind(db, ORG, row_ids=[1]),
        lambda: table_repository.is_form_in_tables(db, 7, ORG), lambda: table_repository.lock_responses(db, [1], ORG),
        lambda: table_repository.lock_runs(db, [1], ORG), lambda: table_repository.lock_given(db, [1], ORG),
        lambda: table_repository.fields_given(db, 1, [1], ORG), lambda: table_repository.forget_given(db, [1], [1], ORG),
        lambda: table_repository.written_from(db, [1], ORG), lambda: table_repository.forget_responses(db, [1], {1}, ORG),
        lambda: table_repository.submissions_in_tables(db, 7, ORG), lambda: repository.versions_in_use(db, ORG),
        lambda: rows_repo.row_values(db, 1, 1, ORG), lambda: rows_repo.delete_rows(db, 1, ORG, [1]),
        lambda: rows_repo.forget_sources(db, ORG, [1], ["a"]),
    ):
        db.sent.clear()
        ask()
        assert db.sent and all(f"organisation_id = {ORG}" in sql for sql in db.sent), db.sent
    table_repository.subjects_behind(db, ORG, row_ids=[1])
    assert "instance_id IS NULL" not in db.sent[-1]  # would be everybody in any row


def test_an_erasure_works_alone_and_a_step_does_not():
    class Recorder(list):
        def execute(self, stmt):
            self.append(str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})))

    db = Recorder()
    table_repository.hold_table_work(db, ORG)
    table_repository.hold_table_work(db, ORG, alone=True)
    table_repository.hold_table_work(db, OTHER)
    assert "pg_advisory_xact_lock_shared(" in db[0] and "pg_advisory_xact_lock(" in db[1]
    keys = [sql.split("CAST(", 1)[1].split(" ")[0] for sql in db]
    assert keys[0] == keys[1] != keys[2]  # one for each organisation
    table_repository.hold_value(db, 1, "name", 5)
    table_repository.hold_value(db, 1, "name", 5.0)
    table_repository.hold_value(db, 1, "name", "5")
    assert db[3] == db[4] != db[5]


# --- what the reviews found ---


def starts(workflow_id=2):
    return node("sub", "sub_workflow", workflow_id=workflow_id, inputs={})


def below(*steps):
    names = ["t", *(n["id"] for n in steps), "d"]
    return document(*steps, node("d", "end"), events=(), form_id=None, fields={},
                    links=[(a, "next", b) for a, b in zip(names, names[1:])])


@pytest.mark.parametrize("step, role, refused", [
    (insert(who="x"), WRITER, False), (insert(who="x"), READER, True), (insert(who="x"), 9, True),
    (act("find", "find", STAFF, **match("name", "x")), READER, False),
    (act("find", "find", STAFF, **match("name", "x")), 9, True),
])
def test_starting_another_workflow_reaches_no_table_the_publisher_cannot(form, step, role, refused):
    """However deep: 2 starts 3, which has the step."""
    form.publish(below(step), id=3)
    form.publish(below(starts(3)), id=2)
    publisher = employee("workflows:publish", "data_tables:read", role=role)
    expected = [("workflow_tables_denied", "sub", "config.workflow_id")] if refused else []
    assert checked(form, starts(), publisher=publisher) == expected
    assert checked(form, starts(), publisher=None) == []


def test_nor_one_it_reads_through_a_link(form):
    with database.SystemSession() as db:
        staff = db.get(DataTable, STAFF)
        staff.definition = {**staff.definition, "access": {"read": [], "write": []}}
        db.commit()
    writer = employee("workflows:publish", "data_tables:read", role=WRITER)
    reading = tell(params={"title": {"var": "rows.add.person.name"}, "body": "x"})
    form.publish(below(insert(who="x"), reading), id=2)
    assert checked(form, starts(), publisher=writer) == [("workflow_tables_denied", "sub", "config.workflow_id")]
    form.publish(below(insert(who="x")), id=2, number=2)
    assert checked(form, starts(), publisher=writer) == []


def test_what_it_says_of_it_names_nothing(form):
    form.publish(below(insert(who="x")), id=2)
    with database.organisation_session(ORG) as db:
        [issue] = checks.check(db, WorkflowDocument.model_validate(straight(starts())), organisation_id=ORG, workflow_id=1,
                               publisher=employee(role=9))
    assert issue.params == {}


@pytest.mark.parametrize("kind", ["update", "upsert"])
def test_a_value_is_worked_out_from_the_row_once_it_is_held(grid, monkeypatch, kind):
    """Another run took one between this one's reading of the row and its turn."""
    put(grid, name="Sara", days=10)
    real = rows_repo.rows_with

    def rows_with(db, *args, lock=False, **kwargs):
        if lock:
            # as Postgres shows it, once the other one is done
            row = db.scalars(select(DataTableRow)).one()
            row.data = {**row.data, "days": row.data["days"] - 1}
            db.flush()
        return real(db, *args, lock=lock, **kwargs)

    monkeypatch.setattr(rows_repo, "rows_with", rows_with)
    less = {"days": {"-": [{"var": "rows.find.days"}, 1]}}
    start(grid, straight(act("find", "find", STAFF, **match("name", "Sara")),
                         act("w", kind, STAFF, **match("name", {"var": "rows.find.name"}), values=less)))
    assert grid.instance.status == "completed" and held(grid, STAFF) == [{"name": "Sara", "days": 8}]


def page(grid, reader, organisation_id=ORG):
    from modules.audit import service as audit_service

    with database.organisation_session(ORG) as db:
        rows = list(db.scalars(select(AuditEvent).where(AuditEvent.entity_type == "workflow_instance")))
        return audit_service._page(db, organisation_id, rows, None, reader=reader).items


@pytest.fixture
def no_names(monkeypatch):
    monkeypatch.setattr("modules.audit.repository.names", lambda *a, **k: {})


READS = employee("workflows:read", "data_tables:read", role=READER)
UNSEEING = employee("workflows:read", "data_tables:read", role=9)


def test_the_log_tells_what_a_table_has_only_to_its_readers(grid, no_names):
    put(grid, name="Twin"), put(grid, name="Twin")
    start(grid, straight(act("none", "find", STAFF, **match("name", "Nobody")), act("w", "find", STAFF, **match("name", "Twin"))))

    def told(reader, organisation_id=ORG):
        items = page(grid, reader, organisation_id)
        return ([i.data.get("result") for i in items if i.action == "workflow.step"],
                [i.data["error"] for i in items if i.action == "workflow.instance_failed"])

    assert told(READS) == (["none"], ["row_ambiguous"])
    for other in (UNSEEING, None, employee(role=READER, organisation_id=OTHER)):
        assert told(other) == ([None], ["table_step_failed"])


def test_nor_by_which_columns_were_filled_or_refused(grid, no_names):
    put(grid, name="Omar")
    start(grid, straight(act("w", "update", STAFF, values={"name": "Mona"}, **match("name", "Omar"))))

    def told(reader):
        [item] = [i for i in page(grid, reader, ORG) if i.action == "workflow.step" and i.data.get("table_id")]
        return {"result", "columns", "column_count", "column"} & set(item.data)

    assert told(READS) == {"result", "columns", "column_count"} and told(UNSEEING) == set()
    # any one of them alone would say what it isn't
    for code in ("row_ambiguous", "row_link_missing", "row_value_invalid", "row_value_missing"):
        assert context.told_error(code, anonymous=False, requester_id=None) == "table_step_failed"


def test_so_do_the_runs(grid, monkeypatch):
    from modules.workflow_instances import service as runs_service

    put(grid, name="Twin"), put(grid, name="Twin")
    start(grid, straight(act("w", "find", STAFF, **match("name", "Twin"))))
    with database.organisation_session(ORG) as db:
        instance = repository.get_instance(db, 1, ORG)
        run = SimpleNamespace(WorkflowInstance=instance, workflow_name="W", form_name="F", type="questionnaire", settings={})
        for reader, error in ((READS, "row_ambiguous"), (UNSEEING, "table_step_failed")):
            seen = runs_service._read_tables(db, [(instance, instance.version)], reader)
            shown = runs_service._summary(run, instance.version, "en", seen)
            assert shown["error"] == error
        assert "match" not in shown["error_message"]
        # a run that stopped for anything else asks for no table
        instance.error = "no_approver"
        monkeypatch.setattr(data_tables, "_readable", lambda *a: pytest.fail("asked"))
        assert runs_service._read_tables(db, [(instance, instance.version)], READS) == set()


def forget_messages(ids):
    with database.organisation_session(ORG) as db:
        retention_repo.delete_workflow_messages(db, organisation_id=ORG, submission_ids=ids)
        db.commit()


def test_a_message_that_quotes_a_row_goes_with_the_response_in_it(grid):
    from modules.notifications import templates

    another(grid, 501)
    start(grid, straight(act("add", "upsert", STAFF, **match("name", "Sara"), values={"phone": q("why")})), submission=501)
    grid.retire(1)
    quoting = tell(params={"title": {"var": "rows.find.phone"}, "body": "x"})
    grid.publish(straight(act("find", "find", STAFF, **match("name", "Sara")), quoting, tell(id="plain")), id=2)
    start(grid)
    assert [n.params.get("quoted_submission_ids") for n in grid.told] == [["501"], None]
    shown = templates.render("system.message", grid.told[0].params, "en")
    assert "501" not in shown.title + shown.body
    assert not any("quoted_submission_ids" in text.title + text.body
                   for texts in templates.TEMPLATES.values() for text in texts.values())
    forget_messages([50])  # no part of an id counts
    assert len(grid.told) == 2
    forget_messages([501])
    assert [n.params["title"] for n in grid.told] == ["Leave"]


def test_so_does_one_that_quotes_a_form_step(grid):
    asked(grid, tell(params={"title": {"var": "forms.fill.cover"}, "body": "x"}))
    [quoting] = [n for n in grid.told if n.template == "system.message"]
    assert quoting.params["quoted_submission_ids"] == ["800"] and quoting.params["title"] == COVER
    forget_messages([800])
    assert [n for n in grid.told if n.template == "system.message"] == []


def test_an_upsert_writes_what_it_looks_for_so_its_link_is_checked_too(form):
    with database.SystemSession() as db:
        staff = db.get(DataTable, STAFF)
        staff.definition = {**staff.definition, "access": {"read": [], "write": []}}
        db.commit()
    writer = employee("workflows:publish", "data_tables:read", role=WRITER)
    assert checked(form, act("w", "upsert", **match("person", 1), values={"who": "x"}), publisher=writer) == [
        ("linked_table_not_found", "w", "config.run.match.column")]
    assert checked(form, act("w", "find", **match("person", 1)), publisher=writer) == []  # only compared


def test_what_a_form_breaks_says_nothing_of_a_table_the_caller_cannot_read(form, monkeypatch):
    monkeypatch.setattr(forms_repo, "names_in_organisation", lambda db, ids, org: {7: "Leave"})
    monkeypatch.setattr(workflows_service.dashboards_service, "broken_by_form", lambda *a: [])
    broken = insert(who="x", gone=1)
    form.publish(straight(broken, tell(params={"title": {"var": "q.gone"}, "body": "x"})))
    form.publish(straight(broken), id=2)

    def told(reader):
        with database.organisation_session(ORG) as db:
            found = workflows_service.affected_by_form(db, 7, reader, "en").workflows
            return {w.id: [i.field for i in w.issues] for w in found}

    assert told(READS) == {1: ["config.params.title", "config.run.values.gone"], 2: ["config.run.values.gone"]}
    assert told(UNSEEING) == {1: ["config.params.title"]}


def test_who_answered_a_form_step_goes_with_that_response(grid):
    asked(grid, insert(who="x", days={"var": "decisions.fill.by"}))
    assert held(grid) == [{"who": "x", "days": 3}] and ("days", 800) in sources(grid)
    erase(grid, 800)
    assert held(grid) == [{"who": "x"}]


def test_what_a_child_is_given_is_read_while_nothing_is_erased(grid, monkeypatch):
    order = []
    hold, value = table_repository.hold_table_work, tables.Step.value
    monkeypatch.setattr(table_repository, "hold_table_work", lambda *a, **k: order.append("hold") or hold(*a, **k))
    monkeypatch.setattr(tables.Step, "value", lambda step, rule: order.append("read") or value(step, rule))
    grid.publish(below(tell()), id=2)
    start(grid, straight(node("sub", "sub_workflow", workflow_id=2, inputs={"a": q("why")})))
    assert order[:2] == ["hold", "read"]


def test_not_applicable_leaves_a_number_empty(grid):
    start(grid, straight(insert(who="na", days="na", cover="na")))
    assert held(grid) == [{"who": "na", "cover": "na"}]


def test_the_longest_answer_is_kept_whole(grid):
    grid.submission.answers = {"1": "5", "2": "x" * 20_000}
    start(grid, straight(insert()))
    assert len(held(grid)[0]["who"]) == 20_000
