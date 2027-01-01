"""E4.1: a workflow that starts another (modules/workflows/sub_workflows.py)."""

import pytest
from sqlalchemy.dialects import postgresql

from modules.workflow_tasks import repository as tasks_repo
from modules.workflows.document import MAX_DEPTH
from tests.test_workflow_failures_e41 import ask, ok, runs  # noqa: F401  (a fixture)
from tests.test_workflow_tasks_e35 import A, R, WORDS, approval, asks, decide, office, someone, tasks  # noqa: F401
from tests.workflow_world import ORG, SECRET, Killed, document, node, straight, world  # noqa: F401  (a fixture)

BELOW = {"events": [], "form_id": None, "fields": {}}  # only another workflow starts it


def calls(id=2, **inputs):
    """trigger -> the other workflow -> an end that says how that ended."""
    return document(
        node("sub", "sub_workflow", workflow_id=id, inputs=inputs),
        node("c", "condition", branches=[{"id": "good", "when": {"==": [{"var": "decisions.sub.outcome"}, A]}}]),
        node("ok", "end", outcome=A), node("no", "end", outcome=R),
        links=[("t", "next", "sub"), ("sub", "next", "c"), ("c", "good", "ok"), ("c", "default", "no")],
    )


@pytest.fixture
def family(runs):  # noqa: F811
    """1 has started 2, which asks 3 to approve."""
    runs.publish(asks(approval(someone(3)), **BELOW), id=2)
    runs.publish(calls(days={"var": "fields.days"}))
    runs.event()
    runs.run()  # the parent
    runs.run()  # the child
    return runs


def parent(world):  # noqa: F811
    return world.instances[0]


def child(world):  # noqa: F811
    return world.instances[1]


# --- starting ---


def test_the_child_is_about_the_same_response_and_knows_only_its_inputs(family):
    one, other = parent(family), child(family)
    assert (one.status, one.current_node_id, one.round, one.depth) == ("waiting", "sub", None, 0)
    assert (other.parent_id, other.parent_step, other.depth, other.workflow_id) == (one.id, 1, 1, 2)
    assert (other.submission_id, other.requester_id, other.unit_id) == (500, 2, one.unit_id)
    assert other.organisation_id == ORG and other.fields == {"days": 5}  # not the "why" of its parent
    assert [t.instance_id for t in tasks(family)] == [other.id]
    # and no more of them, however often the job runs
    family.run()
    assert len(family.instances) == 2


def test_a_step_that_dies_starts_no_child(runs, monkeypatch):  # noqa: F811
    from modules.workflows import engine

    runs.publish(straight(node("w", "wait", duration={"amount": 1, "unit": "days"})), id=2)
    runs.publish(document(node("done", "end"), links=[("t", "next", "done")], **BELOW), id=2, number=2)
    runs.publish(calls())
    runs.event()
    with monkeypatch.context() as broken:
        def dies(*args, **kwargs):
            raise Killed

        broken.setattr(engine, "record", dies)  # the child is written, and not yet saved
        with pytest.raises(Killed):
            runs.run()
    assert len(runs.instances) == 1
    runs.later(minutes=10)
    runs.run()
    assert len(runs.instances) == 2


@pytest.mark.parametrize("change, error", [
    (lambda w: w.retire(2), "workflow_not_live"),
    (lambda w: w.publish(straight(), id=2, number=2), "workflow_has_events"),
    (lambda w: w.publish(document(node("d", "end"), links=[("t", "next", "d")], events=(), form_id=8, fields={}),
                         id=2, number=2), "workflow_other_form"),
])
def test_what_changed_since_it_was_published(runs, change, error):  # noqa: F811
    runs.publish(document(node("d", "end"), links=[("t", "next", "d")], **BELOW), id=2)
    runs.publish(calls())
    runs.event()
    change(runs)
    runs.run()
    assert (parent(runs).status, parent(runs).error) == ("failed", error) and len(runs.instances) == 1


def test_another_organisation_s_workflow_is_not_live(runs):  # noqa: F811
    runs.publish(document(node("d", "end"), links=[("t", "next", "d")], **BELOW), id=2, organisation_id=20)
    runs.publish(calls())
    runs.event()
    runs.run()
    assert parent(runs).error == "workflow_not_live"


def test_the_depth_ends_somewhere(runs):  # noqa: F811
    # published before each other, two can lead to each other
    runs.publish(document(node("s", "sub_workflow", workflow_id=2), node("d", "end"),
                          links=[("t", "next", "s"), ("s", "next", "d")], **BELOW), id=2)
    runs.publish(calls())
    runs.event()
    for _ in range(MAX_DEPTH + 3):
        runs.run()
    assert [i.depth for i in runs.instances] == list(range(MAX_DEPTH + 1))
    assert [i.status for i in runs.instances] == ["waiting"] * MAX_DEPTH + ["failed"]
    assert runs.instances[-1].error == "too_deep"


# --- its result ---


@pytest.mark.parametrize("vote, at_end", [(A, "ok"), (R, "no")])
def test_how_it_ended_comes_back(family, vote, at_end):
    decide(family, 3, tasks(family)[0].id, vote, comment=WORDS)
    family.run()  # the child ends
    result = parent(family).decisions["sub"]
    assert (result["outcome"], result["by"], result["comment"]) == (vote, None, WORDS if vote == R else None)
    assert (parent(family).status, child(family).status) == ("running", "completed")
    family.run()
    assert (parent(family).status, parent(family).current_node_id) == ("completed", at_end)


def test_only_the_first_workflow_tells_the_sender(family):
    decide(family, 3, tasks(family)[0].id, R, comment=WORDS)
    family.run()
    assert [n.template for n in family.told if n.recipient_id == 2] == []
    family.run()
    [told] = [n for n in family.told if n.recipient_id == 2]
    assert (told.template, told.params["reason"]) == ("workflow.rejected_because", WORDS)


def test_what_the_sender_reads_goes_by_the_first_workflow():
    sql = []

    class Asked:
        def execute(self, stmt):
            sql.append(str(stmt.compile(dialect=postgresql.dialect())))
            return self

        def all(self):
            return []

    assert tasks_repo.sender_decisions(Asked(), ORG, [500]) == {}
    unfinished, finished = " ".join(sql[0].split()).split(" WHERE ")[1].split(" OR ")
    # an approval in any of them holds the response; only the first one's end is its outcome
    assert "workflow_versions.document @> " in unfinished and "parent_id" not in unfinished
    assert "workflow_instances.outcome IN" in finished and "workflow_instances.parent_id IS NULL" in finished


def test_the_same_workflow_twice_for_one_response(runs):  # noqa: F811
    runs.publish(document(node("d", "end", outcome=A), links=[("t", "next", "d")], **BELOW), id=2)
    runs.publish(document(
        node("a", "sub_workflow", workflow_id=2), node("b", "sub_workflow", workflow_id=2), node("d", "end"),
        links=[("t", "next", "a"), ("a", "next", "b"), ("b", "next", "d")],
    ))
    runs.event()
    for _ in range(5):
        runs.run()
    assert [(i.status, i.parent_id) for i in runs.instances] == [
        ("completed", None), ("completed", 1), ("completed", 1),
    ]
    assert set(parent(runs).decisions) == {"a", "b"}


# --- when it goes wrong ---


def test_one_that_fails_leaves_the_parent_waiting_and_retried_goes_on_for_both(runs):  # noqa: F811
    runs.publish(asks(approval(someone(5)), **BELOW), id=2)
    runs.publish(calls())
    runs.event()
    runs.run()
    runs.run()
    assert (parent(runs).status, child(runs).status, child(runs).error) == ("waiting", "failed", "no_approver")
    runs.people[5].is_active = True
    ok(ask(runs, "POST", "/2/retry"))
    runs.run()
    decide(runs, 5, tasks(runs)[0].id, A)
    runs.run()
    runs.run()
    assert (parent(runs).status, parent(runs).outcome) == ("completed", A)


def test_cancelling_the_child_stops_the_parent_which_can_start_another(family):
    ok(ask(family, "POST", "/2/cancel"))
    one = parent(family)
    assert (one.status, one.error, one.error_node_id) == ("failed", "sub_workflow_cancelled", "sub")
    assert child(family).status == "cancelled" and tasks(family)[0].status == "cancelled"
    ok(ask(family, "POST", "/1/retry"))
    family.run()
    assert [(i.status, i.parent_step) for i in family.instances] == [
        ("waiting", None), ("cancelled", 1), ("running", 2),
    ]


def test_cancelling_the_parent_reaches_everything_below(runs):  # noqa: F811
    runs.publish(asks(approval(someone(3)), **BELOW), id=3)
    runs.publish(document(node("s", "sub_workflow", workflow_id=3), node("d", "end"),
                          links=[("t", "next", "s"), ("s", "next", "d")], **BELOW), id=2)
    runs.publish(calls())
    runs.event()
    for _ in range(3):
        runs.run()
    assert [i.status for i in runs.instances] == ["waiting"] * 3 and tasks(runs)[0].status == "open"
    children = ok(ask(runs, "GET", "/1"))["children"]
    assert children == [{"id": 2, "workflow_name": "W2", "status": "waiting", "outcome": None}]
    ok(ask(runs, "POST", "/1/cancel"))
    assert [i.status for i in runs.instances] == ["cancelled"] * 3 and tasks(runs)[0].status == "cancelled"
    assert len(runs.log("workflow.instance_cancelled")) == 3 and runs.log("workflow.instance_failed") == []


def test_a_child_that_would_return_the_response_stops(runs):  # noqa: F811
    runs.publish(asks(approval(someone(3), on_reject="return"), **BELOW), id=2)
    runs.publish(calls())
    runs.event()
    runs.run()
    runs.run()
    decide(runs, 3, tasks(runs)[0].id, R)
    runs.run()
    assert (child(runs).status, child(runs).error) == ("failed", "return_in_sub")


# --- privacy ---


def test_nothing_of_the_answers_is_logged(family):
    assert SECRET not in str([e.data for e in family.log()])
    [started] = [e for e in family.log("workflow.instance_started") if e.entity_id == 2]
    assert started.data["parent_instance_id"] == 1 and started.actor_id is None


def test_retention_empties_the_child_too(family):
    import db as database
    from modules.retention import repository as retention_repo

    with database.SystemSession() as db:
        retention_repo.clear_workflow_data(db, organisation_id=ORG, submission_ids=[500])
        db.commit()
    assert child(family).fields == {} == parent(family).fields
