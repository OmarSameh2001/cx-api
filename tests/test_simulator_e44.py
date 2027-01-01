"""E4.4: the simulator (modules/workflows/simulator.py) goes the way the engine
goes, changes nothing and tells nobody more than they may look up; and the way
of a run that took place (GET /workflow-instances/{id}/path). The engine, the
requests and the decisions run for real, on workflow_world.py."""

from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

import db as database
from modules.audit import repository as audit_repo
from modules.data_tables.model import DataTableRow
from modules.employees import repository as employees_repo
from modules.forms.model import FormField
from modules.units import repository as units_repo
from modules.workflow_tasks.model import WorkflowTask
from modules.workflows import approvals, simulator
from modules.workflows.document import WorkflowDocument
from modules.workflows.dto import SimulationRequest
from modules.workflows.model import Workflow
from tests.conftest import employee_token, republish
from tests.test_form_steps_e41 import begun, desk, send  # noqa: F401  (a fixture)
from tests.test_workflow_failures_e41 import runs  # noqa: F401  (a fixture)
from tests.test_workflow_tables_e43 import LEAVES, STAFF, THEIRS, act, grid, insert, match, put, q  # noqa: F401
from tests.test_workflow_tasks_e35 import (  # noqa: F401
    A, HOLDS_HR, HR, KEY, R, approval, asks, call, decide, make_anonymous, office, someone, tasks,
)
from tests.workflow_world import ORG, OTHER, REVIEW, SECRET, document, node, straight, tell, world  # noqa: F401

ALL = ("employees:read", "workflows:update", "workflows:read", "forms:read", "submissions:read", "data_tables:read", "data_tables:update")
BACK = "returned"


@pytest.fixture
def desktop(grid, runs, monkeypatch):  # noqa: F811
    monkeypatch.setattr(employees_repo, "get_employee", lambda db, id: runs.people.get(id))
    monkeypatch.setattr(
        units_repo, "names_in_organisation",
        lambda db, ids, organisation_id, *, within=None: {
            i: runs.units[i].name for i in ids if i in runs.units and runs.units[i].organisation_id == organisation_id
            and (within is None or i in within)
        },
    )
    monkeypatch.setattr(audit_repo, "readable_responses", lambda db, ids, **who: set(ids) if who["every_form"] else set())
    return runs


def headers(*permissions, units=(40, 50), **more):
    return employee_token(**{
        "id": 8, "organisation_id": ORG, "role_id": HR, "unit_id": 50, "permissions": permissions or ALL,
        "assigned_unit_ids": units, **more,
    })


def draft(world, doc=None, id=1, organisation_id=ORG):  # noqa: F811
    """Workflow `id` with this draft."""
    if id not in [w.id for w in world.rows(Workflow)]:
        world.publish(doc or straight(), id=id, organisation_id=organisation_id)
    with database.SystemSession() as db:
        db.get(Workflow, id).draft = WorkflowDocument.model_validate(doc or straight()).to_json()
        db.commit()


def post(world, id=1, *, who=None, **body):  # noqa: F811
    return world.client.post(f"/workflows/{id}/simulate", json=body, headers=who or headers())


def simulated(world, doc, **body):  # noqa: F811
    draft(world)
    body = {"requester_id": 2, "answers": {"days": "5", "why": SECRET}, **body}
    answer = post(world, document=doc, **body)
    assert answer.status_code == 200, answer.text
    return answer.json()


def step(read, node_id):
    return next(s for s in read["steps"] if s["node_id"] == node_id)


def refused(answer, status, code):
    assert (answer.status_code, answer.json()["error"]) == (status, code), answer.text


# --- the same way as the engine --------------------------------------------------------


def days(op, n):
    return {op: [q("days"), n]}


def branching(**branches):
    """trigger -> a condition -> an end for each branch, and "default"."""
    return document(
        node("c", "condition", branches=[{"id": k, "when": v} for k, v in branches.items()]),
        *(node(f"end_{k}", "end") for k in (*branches, "default")),
        links=[("t", "next", "c"), *(("c", k, f"end_{k}") for k in (*branches, "default"))],
    )


def voted(mode, *people, **config):
    return asks(approval(*(people or (someone(3), someone(4), someone(6))), mode=mode, **config))


LOOP = document(
    approval(), node("fix", "task", assignees=[{"kind": "requester"}]), node("ok", "end", outcome=A),
    links=[("t", "next", "ask"), ("ask", "approved", "ok"), ("ask", "rejected", "fix"), ("fix", "next", "ask", 2)],
)
CHILD = asks(approval(someone(3)), events=[], form_id=None, fields={})
PARENT = document(
    node("sub", "sub_workflow", workflow_id=2, inputs={"days": q("days")}),
    node("c", "condition", branches=[{"id": "good", "when": {"==": [{"var": "decisions.sub.outcome"}, A]}}]),
    node("ok", "end", outcome=A), node("no", "end", outcome=R),
    links=[("t", "next", "sub"), ("sub", "next", "c"), ("c", "good", "ok"), ("c", "default", "no")],
)
TABLES = document(
    act("find", "find", STAFF, **match("name", "Sara")),
    act("add", "insert", values={"who": {"var": "rows.find.phone"}, "days": q("days"), "person": {"var": "rows.find.id"}}),
    act("more", "upsert", STAFF, **match("name", "Omar"), values={"days": {"+": [{"var": "rows.add.days"}, 1]}}),
    act("again", "find", STAFF, **match("days", 6)),
    node("c", "condition", branches=[{"id": "b", "when": {"and": [
        {"==": [{"var": "rows.add.person.phone"}, "123"]}, {"==": [{"var": "rows.again.name"}, "Omar"]},
    ]}}]),
    node("ok", "end", outcome=A), node("no", "end", outcome=R),
    links=[("t", "next", "find"), ("find", "next", "add"), ("add", "next", "more"), ("more", "next", "again"),
           ("again", "next", "c"), ("c", "b", "ok"), ("c", "default", "no")],
)

# name: (document, decisions, how it ends)
WAYS = {
    "linear": (straight(REVIEW, tell()), {}, "completed"),
    "first branch": (branching(a=days(">", 3), b=days(">", 1)), {}, "completed"),
    "second branch": (branching(a=days(">", 30), b=days(">", 1)), {}, "completed"),
    "default branch": (branching(a=days(">", 30), b=None), {}, "completed"),
    "any approves": (voted("any"), {}, A),
    "all approve": (voted("all"), {"ask": [A]}, A),
    "all, one rejects": (voted("all"), {"ask": [R]}, R),
    "majority rejects": (voted("majority"), {"ask": [R]}, R),
    "in turn": (voted("sequential"), {}, A),
    "a role": (voted("any", HOLDS_HR), {}, A),
    "a task and a message": (straight(node("do", "task", assignees=[someone(4)]), tell({"kind": "unit_head"})), {}, "completed"),
    "loop": (LOOP, {"ask": [R, A]}, A),
    "loop too often": (LOOP, {"ask": [R]}, "max_passes"),
    "sent back": (voted("any", on_reject="return"), {"ask": [BACK, A]}, A),
    "wait": (straight(node("w", "wait", duration={"amount": 2, "unit": "days"})), {}, "completed"),
    "wait, no date": (straight(node("w", "wait", until=q("why"))), {}, "wait_date_invalid"),
    "sub-workflow approves": (PARENT, {"sub": [A]}, A),
    "sub-workflow rejects": (PARENT, {"sub": [R]}, R),
    "tables": (TABLES, {}, A),
    "two rows match": (straight(act("find", "find", STAFF, **match("phone", "555"))), {}, "row_ambiguous"),
    "a column left empty": (straight(insert(days=q("days"))), {}, "row_value_missing"),
    "a form": (straight(node("fill", "form", form_id=8, assignee=someone(3))), {}, "completed"),
    "nobody to approve": (voted("any", someone(5)), {}, "no_approver"),
    "one of all is missing": (voted("all", someone(5), someone(3)), {}, "no_approver"),
    "their own request": (voted("any", someone(2)), {}, "no_approver"),
}


def by_hand(world, decisions):  # noqa: F811
    """What people do until the run is over, as `decisions` says."""
    world.event()
    visits, rounds = {}, {}
    for _ in range(40):
        world.later(days=3)
        world.run()
        if world.instances[0].status in ("completed", "failed"):
            return world.instances[0]
        task = next((t for t in tasks(world) if t.status == "open"), None)
        if task is None:
            continue
        node_id = task.node_id if task.instance_id == 1 else "sub"
        if task.kind == "approval":
            if task.round not in rounds:
                rounds[task.round] = visits.get(node_id, 0)
                visits[node_id] = rounds[task.round] + 1
            said = decisions.get(node_id, [A])
            outcome = said[min(rounds[task.round], len(said) - 1)]
            done = decide(world, task.assignee_id or 6, task.id, R if outcome == BACK else outcome)
        elif task.kind == "revision":
            done = call(world, 2, "POST", f"/{task.id}/resubmit", {"answers": {"1": "5", "2": SECRET}, "decision_key": KEY})
        elif task.kind == "form":
            send(world, begun(world, task.assignee_id, task))
            continue
        else:
            done = decide(world, task.assignee_id, task.id, "done")
        assert done.status_code == 200, done.text
    raise AssertionError("it never ended")


@pytest.mark.parametrize("name", WAYS)
def test_it_goes_the_way_the_engine_goes(desktop, name):
    doc, decisions, end = WAYS[name]
    desktop.publish(CHILD, id=2)
    for row in ({"name": "Sara", "phone": "123"}, {"name": "A", "phone": "555"}, {"name": "B", "phone": "555"}):
        put(desktop, **row)
    read = simulated(desktop, doc, decisions=decisions)
    assert [s["n"] for s in read["steps"]] == list(range(1, len(read["steps"]) + 1))
    assert read["steps"][0]["node_id"] == "t"
    walked = [(s["node_id"], s["port"]) for s in read["steps"][1:] if s["status"] != "stopped"]
    assert read["outcome"] == end if read["stopped"] is None else read["stopped"]["code"] == end

    desktop.publish(doc, number=2)
    one = by_hand(desktop, decisions)
    assert (one.outcome if one.status == "completed" else one.error) == end
    if read["stopped"] is not None:
        assert (one.error_node_id, one.status) == (read["steps"][-1]["node_id"], "failed")
    taken = []
    for entry in desktop.log("workflow.step"):
        if entry.entity_id != 1:
            continue
        at = (entry.data["node"], BACK if entry.data.get("resubmitted") else entry.data.get("port"))
        if taken and taken[-1] == (at[0], None):
            taken.pop()  # it waited there
        taken.append(at)
    if one.status == "failed" and taken and taken[-1] == (one.error_node_id, None):
        taken.pop()
    assert walked == taken


@pytest.mark.parametrize("mode", ["any", "all", "majority", "sequential"])
def test_whom_it_asks_is_whom_the_engine_asks(desktop, mode):
    desktop.people[2].role_id = HR
    doc = voted(mode, {"kind": "manager"}, HOLDS_HR, {"kind": "unit_head"})
    asked = step(simulated(desktop, doc), "ask")
    assert [p["id"] for p in asked["people"]] == [3, 6, 7] and asked["hidden_people"] == 0
    assert asked["flags"] == ["requester_excluded"] and asked["status"] == "assumed"
    desktop.publish(doc, number=2)
    desktop.event()
    desktop.run()
    expected = {3, 6, 7} if mode != "any" else {3, None}  # a role is one task, for whoever takes it
    assert {t.assignee_id for t in tasks(desktop)} == expected


# --- the answers and the score ----------------------------------------------------------


def test_answers_go_by_key_or_id_and_a_score_can_be_given(desktop):
    doc = branching(low={"<": [{"var": "submission.score"}, 50]}, many=days(">", 3))
    assert step(simulated(desktop, doc, score=20), "c")["port"] == "low"
    read = simulated(desktop, doc, answers={"1": "9"})  # an unscored form
    assert step(read, "c")["port"] == "many" and read["score"] is None


def test_an_answer_a_submit_refuses_is_a_problem_and_no_answer(desktop):
    read = simulated(desktop, branching(none={"empty": q("days")}), answers={"days": "many"})
    [problem] = read["form"]["problems"]
    assert problem["field"] == "days" and problem["message"]
    assert step(read, "c")["port"] == "none"


def test_it_does_not_start_when_the_filter_does_not_hold(desktop):
    read = simulated(desktop, {**straight(), **{"nodes": [
        node("t", "trigger", form_id=7, filter=days(">", 50)), node("done", "end")]}})
    assert [s["status"] for s in read["steps"]] == ["stopped"] and read["stopped"]["code"] == "simulate_filter"


def test_an_unfinished_draft_stops_where_it_is_unfinished(desktop):
    assert simulated(desktop, {"schema": "workflow/1.0", "nodes": [], "edges": []})["stopped"]["code"] == "simulate_no_trigger"
    for unfinished, code in (
        (node("x", "approval"), "no_approver"), (node("x", "task"), "no_assignee"), (node("x", "form"), "form_unavailable"),
        (node("x", "action"), "action_unknown"), (node("x", "notify"), "template_unknown"),
        (node("x", "sub_workflow"), "workflow_not_live"), (act("x", "insert", None), "table_missing"),
    ):
        assert simulated(desktop, straight(unfinished))["stopped"]["code"] == code
    alone = document(node("x", "wait"), links=[("t", "next", "x")])
    assert simulated(desktop, alone)["stopped"]["code"] == "port_unconnected"


def test_a_loop_without_a_limit_ends_too(desktop):
    doc = document(node("a", "wait"), node("b", "wait"), links=[("t", "next", "a"), ("a", "next", "b"), ("b", "next", "a")])
    read = simulated(desktop, doc)
    assert read["stopped"]["code"] == "simulate_too_long" and len(read["steps"]) == simulator.MAX_STEPS


def test_a_decision_the_step_can_t_come_to_is_refused(desktop):
    draft(desktop, voted("any"))
    refused(post(desktop, decisions={"ask": [BACK]}), 422, "workflows.simulate_decision")
    assert post(desktop, decisions={"gone": ["x"]}).status_code == 200  # a step deleted since


def test_the_document_is_checked_like_a_draft(desktop):
    draft(desktop)
    answer = post(desktop, document={**straight(), "edges": [{"id": "e", "source": "t", "target": "gone"}]})
    assert answer.status_code == 422 and answer.json()["detail"][0]["loc"][:2] == ["body", "document"]


# --- nothing is changed --------------------------------------------------------------------


def everything(world):  # noqa: F811
    from sqlalchemy import text

    with world.engine.begin() as connection:
        names = [r[0] for r in connection.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))]
    return {name: world.rows_of(name) for name in names}


@pytest.mark.parametrize("name", WAYS)
def test_nothing_is_written(desktop, monkeypatch, name):
    draft(desktop)
    desktop.publish(CHILD, id=2)
    put(desktop, name="Sara", phone="123")
    before, flushed = everything(desktop), []
    flush = Session.flush
    monkeypatch.setattr(Session, "flush", lambda self, *a: flushed.append(1) or flush(self, *a))
    monkeypatch.setattr(Session, "commit", lambda self: flushed.append(2))
    answer = post(desktop, document=WAYS[name][0], requester_id=2, answers={"days": "5"}, decisions=WAYS[name][1])
    assert answer.status_code == 200 and everything(desktop) == before and not flushed
    for s in answer.json()["steps"]:
        writes = s["type"] == "action" and s["node_id"] not in ("find", "again") and s["status"] != "stopped"
        assert ("not_written" in s["flags"]) >= writes and ("not_sent" in s["flags"]) == (s["type"] == "notify")


@pytest.mark.parametrize("flush", [False, True])
def test_a_simulation_that_would_write_fails_and_is_undone(desktop, monkeypatch, flush):
    draft(desktop, voted("any"))

    def careless(find, rules, *args, **kwargs):
        find(rules[0])
        opened[0].add(WorkflowTask(organisation_id=ORG, instance_id=1, node_id="ask", round=1, position=0, kind="approval"))
        if flush:
            opened[0].flush()
        return [], []

    monkeypatch.setattr(approvals, "seats_of", careless)
    with database.organisation_session(ORG) as db:
        opened = [db]
        employee = SimpleNamespace(id=8, organisation_id=ORG, is_admin=True, permissions=list(ALL), assigned_unit_ids=[], role_id=HR)
        with pytest.raises(RuntimeError):
            simulator.simulate(db, WorkflowDocument.model_validate(voted("any")), SimulationRequest(requester_id=2), employee, "en")
        assert not db.new and not db.in_transaction()
    assert desktop.rows(WorkflowTask) == []


# --- who may, and what it tells them ----------------------------------------------------------


def test_who_may_simulate(desktop):
    draft(desktop)
    refused(post(desktop, who=headers("workflows:read", "workflows:publish")), 403, "auth.permissions_missing")
    assert desktop.client.post("/workflows/1/simulate", json={}).status_code == 401
    refused(post(desktop, who=headers(*ALL, id=90, organisation_id=OTHER, is_admin=True)), 404, "workflows.not_found")
    refused(post(desktop, 99), 404, "workflows.not_found")


@pytest.mark.parametrize("body, code", [
    ({"requester_id": 90}, "employees.not_found"), ({"requester_id": 999}, "employees.not_found"),
    ({"requester_id": 4}, "employees.not_found"), ({"unit_id": 60}, "units.not_found"),
    ({"unit_id": 999}, "units.not_found"), ({"unit_id": 50}, "units.not_found"),
])
def test_somebody_or_a_unit_they_can_t_look_up_is_a_404(desktop, body, code):
    draft(desktop)
    refused(post(desktop, who=headers(units=(40,)), **body), 404, code)


def seen(world, doc, *permissions, units=(40,), **body):  # noqa: F811
    draft(world)
    answer = post(world, who=headers(*permissions, units=units), document=doc, **{
        "requester_id": 2, "answers": {"days": "5"}, **body})
    assert answer.status_code == 200, answer.text
    return answer.json()


def alike(first, *others):
    assert all(o == first for o in others), others
    return first


def test_a_person_written_in_the_document_is_not_named(desktop):
    """4 is in another unit, 5 is deactivated there, 90 is another organisation's, 999 nobody."""
    asked = alike(*(step(seen(desktop, asks(approval(someone(i)))), "ask") for i in (4, 5, 90, 999)))
    assert (asked["people"], asked["hidden_people"], asked["flags"]) == ([], 1, ["lookup_hidden"])


@pytest.mark.parametrize("rule", [{"kind": "unit_head"}, {"kind": "role", "role_id": HR}, {"kind": "role", "role_id": 77}])
@pytest.mark.parametrize("mode", ["any", "all"])
def test_a_unit_written_in_the_document_tells_nothing(desktop, rule, mode):
    """Not who heads it or how many hold a role there, nor whether it exists."""
    told = alike(*(seen(desktop, voted(mode, {**rule, "unit_id": i})) for i in (50, 60, 999)))
    assert told["outcome"] == A and step(told, "ask")["hidden_people"] == 1


def test_a_manager_they_can_t_look_up_is_counted(desktop):
    read = seen(desktop, voted("all", {"kind": "manager"}, {"kind": "manager", "levels": 2}))
    asked = step(read, "ask")
    assert asked["people"] == [{"id": 3, "name": "P3"}] and asked["hidden_people"] == 1
    # nor by a rule on who decided
    by = document(
        approval({"kind": "manager", "levels": 2}),
        node("c", "condition", branches=[{"id": "b", "when": {"==": [{"var": "decisions.ask.by"}, 4]}}]),
        node("x", "end"), node("y", "end"),
        links=[("t", "next", "ask"), ("ask", "approved", "c"), ("ask", "rejected", "y"), ("c", "b", "x"), ("c", "default", "y")],
    )
    turn = step(seen(desktop, by), "c")
    assert (turn["port"], turn["flags"]) == ("default", ["lookup_hidden"])
    assert step(seen(desktop, by, units=(40, 50)), "c")["port"] == "b"


def test_nor_who_a_message_goes_to(desktop):
    told = step(seen(desktop, straight(tell(someone(4), someone(3)))), "tell")
    assert told["people"] == [{"id": 3, "name": "P3"}] and told["hidden_people"] == 1
    assert sorted(told["flags"]) == ["lookup_hidden", "not_sent"]


def test_a_unit_s_type_is_told_only_to_who_may_look_it_up(desktop):
    doc = branching(b={"==": [{"var": "unit.type"}, "branch"]})
    picker = (*ALL, "employees:update")  # finds everybody, and only their own units
    hidden = step(seen(desktop, doc, *picker, requester_id=4), "c")
    assert (hidden["port"], hidden["flags"]) == ("default", ["lookup_hidden"])
    assert step(seen(desktop, doc, units=(40, 50), requester_id=4), "c")["port"] == "b"


def test_rows_of_a_table_they_can_t_read_give_nothing(desktop):
    put(desktop, name="Sara", phone="1")
    put(desktop, THEIRS, OTHER, name="Sara", phone="1")

    def looks(table):
        return document(
            act("find", "find", table, **match("name", "Sara")),
            node("c", "condition", branches=[{"id": "b", "when": {"==": [{"var": "rows.find.phone"}, "1"]}}]),
            node("x", "end"), node("y", "end"),
            links=[("t", "next", "find"), ("find", "next", "c"), ("c", "b", "x"), ("c", "default", "y")],
        )

    mine = ("workflows:update", "forms:read", "submissions:read", "data_tables:read")  # not among the table's readers
    told = alike(*(seen(desktop, looks(i), *mine) for i in (STAFF, THEIRS, 999)))
    assert step(told, "find")["flags"] == ["lookup_hidden"] and step(told, "find")["detail"] is None
    assert (step(told, "c")["port"], step(told, "c")["flags"]) == ("default", ["lookup_hidden"])
    assert step(seen(desktop, looks(THEIRS)), "find")["flags"] == ["lookup_hidden"]  # who manages every table of their own
    assert step(seen(desktop, looks(STAFF)), "c")["port"] == "b"


def test_a_link_into_a_table_they_can_t_read_gives_nothing(desktop):
    with database.SystemSession() as db:
        from modules.data_tables.model import DataTable

        for id, readers in ((LEAVES, [HR]), (STAFF, [])):
            table = db.get(DataTable, id)
            table.definition = {**table.definition, "access": {"read": readers, "write": []}}
        db.commit()
    put(desktop, LEAVES, who="Sara", person=put(desktop, name="Sara", phone="1"))
    doc = document(
        act("find", "find", LEAVES, **match("who", "Sara")),
        node("c", "condition", branches=[{"id": "b", "when": {"==": [{"var": "rows.find.person.phone"}, "1"]}}]),
        node("x", "end"), node("y", "end"),
        links=[("t", "next", "find"), ("find", "next", "c"), ("c", "b", "x"), ("c", "default", "y")],
    )
    turn = step(seen(desktop, doc, "workflows:update", "forms:read", "submissions:read", "data_tables:read"), "c")
    assert (turn["port"], turn["flags"]) == ("default", ["lookup_hidden"])
    assert step(seen(desktop, doc), "c")["port"] == "b"


def test_a_form_they_can_t_read_is_as_one_that_is_not_there(desktop):
    desktop.form.fields.append(FormField(id=3, key="secret", question="?", type="number", order=3, is_required=True, score_weight=0.0))
    republish(desktop.form)
    desktop.form.settings = {"anonymous": True}

    def of(form_id):
        return {**branching(b=days("==", "5")), "nodes": [
            {**n, "config": {**n["config"], "form_id": form_id}} if n["type"] == "trigger" else n
            for n in branching(b=days("==", "5"))["nodes"]]}

    told = alike(*(seen(desktop, of(i), "workflows:update") for i in (7, 999)))
    assert told["steps"][0]["flags"] == ["lookup_hidden"] and told["form"]["problems"] == []
    assert step(told, "c")["port"] == "b"  # the answer as it was sent
    fills = [step(seen(desktop, straight(node("f", "form", form_id=i, assignee=someone(3))), "workflows:update"), "f") for i in (8, 999)]
    assert alike(*fills)["flags"] == ["lookup_hidden"]


def test_who_may_not_see_the_answer_key_gets_no_score(desktop, monkeypatch):
    desktop.form.type = "exam"
    desktop.form.fields[0].right_answer, desktop.form.fields[0].score_weight = "5", 1.0
    republish(desktop.form)
    doc = branching(b={"==": [{"empty": {"var": "submission.score"}}, False]})
    read = seen(desktop, doc, "workflows:update", "forms:read")
    assert read["score"] is None and read["steps"][0]["flags"] == ["lookup_hidden"] and step(read, "c")["port"] == "default"


def test_on_an_anonymous_form_nobody_is_the_requester(desktop):
    make_anonymous(desktop)
    read = simulated(desktop, asks(approval()))
    assert read["stopped"]["code"] == "no_approver" and step(read, "ask")["flags"] == ["no_approver"]


def test_another_workflow_is_named_only_to_who_reads_workflows(desktop):
    desktop.publish(CHILD, id=2)
    assert step(seen(desktop, PARENT), "sub")["detail"] == "W2"
    for id in (2, 99):
        doc = {**PARENT, "nodes": [{**n, "config": {**n["config"], "workflow_id": id}} if n["id"] == "sub" else n for n in PARENT["nodes"]]}
        told = step(seen(desktop, doc, "workflows:update", "forms:read", "submissions:read"), "sub")
        assert (told["detail"], told["flags"], told["port"]) == (None, ["lookup_hidden"], "next")


# --- the way a run went ---------------------------------------------------------------------------


READS = ("workflows:read", "submissions:read", "data_tables:read", "data_tables:update")


def path(world, *permissions, id=1, **who):  # noqa: F811
    return world.client.get(f"/workflow-instances/{id}/path", headers=headers(*(permissions or READS), **who))


def went(world, *permissions, **who):  # noqa: F811
    answer = path(world, *permissions, **who)
    assert answer.status_code == 200, answer.text
    return answer.json()


def visited(read):
    return [(v["n"], v["node_id"], v["port"]) for v in read["visited"]]


def begin(world, doc):  # noqa: F811
    world.publish(doc)
    world.event()
    world.run()


TURN = document(
    node("c", "condition", branches=[{"id": "many", "label": "Many", "when": days(">", 3)}]), approval(),
    node("ok", "end", outcome=A), node("no", "end", outcome=R),
    links=[("t", "next", "c"), ("c", "many", "ask"), ("c", "default", "ok"), ("ask", "approved", "ok"), ("ask", "rejected", "no")],
)


def test_the_way_of_a_run(desktop):
    begin(desktop, TURN)
    read = went(desktop)
    assert visited(read) == [(1, "c", "many"), (2, "ask", None)]
    assert (read["current_node_id"], read["error_node_id"], read["hidden"], read["status"]) == ("ask", None, False, "waiting")
    assert all(v["at"] for v in read["visited"])
    # the picture only, without any setting
    assert all(set(n) == {"id", "type", "name", "position"} for n in read["document"]["nodes"])
    assert all(set(e) == {"id", "source", "port", "target"} for e in read["document"]["edges"])
    assert "Many" not in str(read) and "approvers" not in str(read) and SECRET not in str(read)
    decide(desktop, 3, tasks(desktop)[0].id)
    desktop.later(minutes=1)
    desktop.run()
    assert visited(went(desktop)) == [(1, "c", "many"), (2, "ask", "approved"), (3, "ok", None)]


def test_a_run_that_began_again_shows_its_way_since(desktop):
    begin(desktop, voted("any", someone(3), on_reject="return"))
    decide(desktop, 3, tasks(desktop)[0].id, R)
    desktop.later(minutes=1)
    desktop.run()
    assert visited(went(desktop)) == [(1, "ask", None)]
    call(desktop, 2, "POST", f"/{tasks(desktop)[-1].id}/resubmit", {"answers": {"1": "2"}, "decision_key": KEY})
    desktop.later(minutes=1)
    desktop.run()
    assert visited(went(desktop)) == [(1, "ask", None)]
    decide(desktop, 3, tasks(desktop)[-1].id)
    desktop.later(minutes=1)
    desktop.run()
    assert visited(went(desktop)) == [(1, "ask", "approved"), (2, "ok", None)]


def test_where_a_run_failed(desktop):
    begin(desktop, asks(approval(someone(5))))
    read = went(desktop)
    assert (read["error_node_id"], read["visited"], read["status"]) == ("ask", [], "failed")


def test_who_may_see_the_way(desktop):
    begin(desktop, TURN)
    assert path(desktop, id=99).status_code == 404
    refused(path(desktop, id=1, organisation_id=OTHER, is_admin=True), 404, "workflows.instance_not_found")
    refused(path(desktop, "workflows:update"), 403, "auth.permissions_missing")


@pytest.mark.parametrize("sender_known", [True, False])
def test_the_way_of_an_anonymous_response_is_hidden(desktop, sender_known):
    begin(desktop, TURN)
    make_anonymous(desktop)
    if not sender_known:
        desktop.change(requester_id=None)
    read = went(desktop)
    assert read["hidden"] and (read["visited"], read["current_node_id"], read["error_node_id"]) == ([], None, None)


def test_which_way_a_condition_went_is_for_who_may_review(desktop):
    begin(desktop, TURN)
    read = went(desktop, "workflows:read")  # the next step would say it
    assert read["hidden"] and read["visited"] == []
    assert not went(desktop)["hidden"]


def test_the_way_by_a_table_they_can_t_read_is_hidden(desktop):
    put(desktop, name="Sara", phone="123")
    begin(desktop, TABLES)
    assert desktop.instance.outcome == A
    mine = went(desktop)
    assert not mine["hidden"] and (5, "c", "b") in visited(mine)  # they can read the table
    theirs = went(desktop, "workflows:read", "submissions:read", "data_tables:read")
    assert theirs["hidden"] and theirs["visited"] == [] and theirs["current_node_id"] is None
    assert desktop.rows(DataTableRow)


def test_a_run_that_has_ended_waits_nowhere(desktop):
    begin(desktop, straight())
    assert desktop.instance.status == "completed" and went(desktop)["current_node_id"] is None


def test_roles_and_managers_are_not_told_without_employees_read(desktop):
    desktop.people[2].role_id = HR
    few = tuple(p for p in ALL if p != "employees:read")
    asked = step(seen(desktop, voted("all", {"kind": "manager"}, HOLDS_HR), *few, units=(40, 50)), "ask")
    assert asked["people"] == [] and asked["hidden_people"] and "requester_excluded" not in asked["flags"]
    turn = step(seen(desktop, branching(b={"==": [{"var": "requester.role"}, HR]}), *few, units=(40, 50)), "c")
    assert (turn["port"], turn["flags"]) == ("default", ["lookup_hidden"])
    # a person the rule itself names is no news
    named = step(seen(desktop, asks(approval(someone(3))), *few, units=(40, 50)), "ask")
    assert [p["id"] for p in named["people"]] == [3]


def test_a_response_about_somebody(desktop):
    doc = asks(approval({"kind": "manager", "of": "subject"}))
    assert step(simulated(desktop, doc), "ask")["flags"] == ["no_approver"]
    assert [p["id"] for p in step(simulated(desktop, doc, requester_id=None, subject_id=2), "ask")["people"]] == [3]
    refused(post(desktop, document=doc, subject_id=99), 404, "employees.not_found")
