"""E3.4, the step engine (modules/workflows/engine.py): each node type, what a
failed step or a killed worker leaves, retries, loops, turns, and what the
audit log says. On SQLite: see workflow_world.py."""

import pytest
from loguru import logger
from sqlalchemy import event as sa_event
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

import db as database
from config import WorkflowsEnv as Env
from modules.audit.model import AuditEvent
from modules.submissions import repository as subs_repo
from modules.submissions.model import Submission
from modules.workflows import engine
from modules.workflows.model import WorkflowInstance
from modules.workflows.steps import Go, StepFailed, Wait, record
from tests.workflow_world import (
    ORG, OTHER, REVIEW, SECRET, Killed, document, node, straight, tell, world,  # noqa: F401  (a fixture)
)

COUNTS = {"steps": 0, "completed": 0, "waiting": 0, "failed": 0, "retrying": 0, "skipped": 0, "broken": 0}


def ran(**counts):
    return {**COUNTS, **counts}


def failed_with(world, error, node_id):
    one = world.instance
    assert (one.status, one.error, one.error_node_id) == ("failed", error, node_id)
    assert one.finished_at is not None and one.outcome is None
    [entry] = world.log("workflow.instance_failed")
    assert entry.data["error"] == error and entry.data["node"] == node_id
    return entry


# --- the nodes ---


def test_a_workflow_runs_to_its_end_in_one_run(world):
    world.publish(document(
        node("c", "condition", branches=[{"id": "long", "when": {">": [{"var": "fields.days"}, 3]}}]),
        REVIEW, tell(), node("ok", "end", outcome="approved"), node("no", "end", outcome="rejected"),
        links=[("t", "next", "c"), ("c", "long", "act"), ("c", "default", "no"), ("act", "next", "tell"),
               ("tell", "next", "ok")],
    ))
    world.event()
    assert world.run() == ran(steps=4, completed=1)
    one = world.instance
    assert (one.status, one.outcome, one.current_node_id, one.step_number, one.attempts) == (
        "completed", "approved", "ok", 4, 0,
    )
    assert one.passes == {"e0": 1, "e1": 1, "e3": 1, "e4": 1} and one.finished_at is not None
    assert world.submission.review_status == "approved"
    assert world.emitted == ["submission.status_changed"]
    # no step asked anybody: only its end changes what charts of runs say (T4.7.6)
    [said] = world.announced
    assert (said.organisation_id, said.aggregate_id, said.payload) == (ORG, one.id, {"workflow_id": one.workflow_id})
    # what its node says, and then the outcome (E3.6)
    assert [(m.recipient_id, m.template, m.organisation_id) for m in world.told] == [
        (2, "system.message", ORG), (2, "workflow.approved", ORG),
    ]
    # finished: nothing is due any more
    world.later(days=1)
    assert world.run() == COUNTS


@pytest.mark.parametrize("days, way, outcome", [("5", "long", "approved"), ("2", "default", "rejected")])
def test_a_condition_takes_its_branch_or_the_default(world, days, way, outcome):
    world.publish(document(
        node("c", "condition", branches=[
            {"id": "never", "when": {"==": [1, 2]}}, {"id": "long", "when": {">": [{"var": "fields.days"}, 3]}},
        ]),
        node("ok", "end", outcome="approved"), node("no", "end", outcome="rejected"),
        links=[("t", "next", "c"), ("c", "never", "no"), ("c", "long", "ok"), ("c", "default", "no")],
    ))
    world.respond(501, days=days)
    world.event(submission=501)
    world.run()
    assert world.instance.outcome == outcome
    step = world.log("workflow.step")[0].data
    assert (step["port"], step.get("branch_index")) == (way, 1 if way == "long" else None)


def test_rules_read_the_live_response_the_fields_and_the_decisions(world):
    seen = {}

    def look(step):
        seen.update(step.data)
        return Go()

    world.executor("action", look)
    world.publish(straight(REVIEW))
    world.event()
    world.change(decisions={"mgr": {"outcome": "approved", "by": 3, "comment": "fine"}})
    world.submission.answers = {"1": "9", "2": SECRET}  # edited since
    world.run()
    assert seen["q"]["days"] == 9 and seen["fields"]["days"] == 5
    assert seen["decisions"]["mgr"]["by"] == 3 and seen["requester"]["id"] == 2


@pytest.mark.parametrize("type_", ["form", "wait", "sub_workflow"])
def test_a_node_nothing_runs_fails_at_once_naming_it(world, type_):
    world.monkeypatch.delitem(engine.EXECUTORS, type_)
    world.publish(document(
        node("later", type_), node("done", "end"), links=[("t", "next", "later"), ("later", "next", "done")],
    ))
    world.event()
    assert world.run() == ran(failed=1)
    entry = failed_with(world, "node_not_supported", "later")
    assert entry.data["node_type"] == type_ and entry.data["step"] == 1


def test_a_node_that_waits_is_left_alone(world):
    world.executor("wait", lambda step: Wait(data={"tasks": 1}))
    world.publish(straight(node("w", "wait")))
    world.event()
    assert world.run() == ran(steps=1, waiting=1)
    assert (world.instance.status, world.instance.current_node_id, world.instance.step_number) == ("waiting", "w", 1)
    assert world.log("workflow.step")[0].data["tasks"] == 1
    world.later(days=30)
    assert world.run() == COUNTS


def test_a_rule_that_cannot_be_worked_out_fails_at_once(world, monkeypatch):
    def broken(rule, data):
        raise ValueError(f"bad value {SECRET}")

    monkeypatch.setattr("modules.workflows.steps.evaluate", broken)
    world.publish(straight(tell()))
    world.event()
    assert world.run() == ran(failed=1)
    failed_with(world, "rule_failed", "tell")


# --- loops and turns ---


def looping(max_passes):
    return document(
        node("a", "condition", branches=[{"id": "again", "when": True}]), node("b", "condition", branches=[]),
        node("done", "end"),
        links=[("t", "next", "a"), ("a", "again", "b"), ("a", "default", "done"), ("b", "default", "a", max_passes)],
    )


def test_a_loop_fails_when_its_edge_is_used_up(world):
    world.publish(looping(3))
    world.event()
    assert world.run() == ran(steps=7, failed=1)
    failed_with(world, "max_passes", "b")
    assert world.instance.passes == {"e0": 1, "e1": 4, "e3": 3}


def test_a_loop_does_not_keep_the_others_waiting(world, monkeypatch):
    monkeypatch.setattr(Env, "WORKFLOWS_STEPS_PER_TURN", 4)
    order = []
    advance = engine._advance
    monkeypatch.setattr(engine, "_advance", lambda db, id, org: order.append(id) or advance(db, id, org))
    world.publish(looping(20), id=1)
    world.publish(straight(), id=2)
    world.event()
    world.run()
    assert order[:6] == [1, 1, 1, 1, 2, 1]  # the second had its turn after four steps
    assert [i.status for i in world.instances] == ["failed", "completed"]


def test_what_is_left_when_time_is_up_goes_on_in_the_next_run(world, monkeypatch):
    clock = iter(range(1000))
    monkeypatch.setattr(engine.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(Env, "WORKFLOWS_RUN_MAX_SECONDS", 2)
    world.publish(straight(tell(id="one"), tell(id="two"), tell(id="three")))
    world.event()
    first = world.run()
    assert first["completed"] == 0 and world.instance.status == "running"
    for _ in range(5):
        world.run()
    assert world.instance.status == "completed" and world.steps() == ["one", "two", "three", "done"]


# --- failures ---


def test_a_failed_step_leaves_no_effects_and_keeps_its_place(world):
    world.publish(straight(tell(id="first"), tell(id="second")))
    world.event()
    notify, tries = engine.EXECUTORS["notify"], []

    def flaky(step):
        result = notify(step)
        step.db.flush()  # it has written its message when it fails
        tries.append(step.node.id)
        if tries.count("second") == 1 and step.node.id == "second":
            raise ConnectionError(f"lost while sending {SECRET}")
        return result

    world.executor("notify", flaky)
    assert world.run() == ran(steps=1, retrying=1)
    one = world.instance
    assert (one.status, one.current_node_id, one.step_number, one.attempts) == ("running", "second", 1, 1)
    assert len(world.told) == 1 and world.steps() == ["first"]

    assert world.run() == COUNTS  # not due yet
    world.later(minutes=1)
    assert world.run() == ran(steps=2, completed=1)
    assert len(world.told) == 2 and world.steps() == ["first", "second", "done"]


def test_a_step_that_keeps_failing_is_given_up_on(world):
    lines = []
    sink = logger.add(lines.append, format="{message}")

    def broken(step):
        raise ConnectionError(f"about {SECRET}")

    world.executor("notify", broken)
    world.publish(straight(tell()))
    world.event()
    for attempt in range(1, Env.WORKFLOWS_MAX_ATTEMPTS):
        assert world.run() == ran(retrying=1)
        assert world.instance.attempts == attempt
        world.later(minutes=2 ** (attempt - 1), seconds=-1)
        assert world.run() == COUNTS
        world.later(seconds=1)
    assert world.run() == ran(failed=1)
    logger.remove(sink)
    entry = failed_with(world, "step_error", "tell")
    # the kind of error, never what it says
    assert entry.data["kind"] == "ConnectionError"
    assert SECRET not in str([entry.data, vars(world.instance)["error"], lines])
    world.later(days=9)
    assert world.run() == COUNTS


def test_a_permanent_failure_is_not_retried_and_leaves_no_effects(world):
    def refuses(step):
        record(step.db, step.instance, "workflow.step", step=99, node="ghost")
        step.db.flush()
        raise StepFailed("review_move")

    world.executor("action", refuses)
    world.publish(straight(REVIEW))
    world.event()
    assert world.run() == ran(failed=1)
    failed_with(world, "review_move", "act")
    assert world.steps() == []


def test_one_that_cannot_even_be_marked_does_not_stop_the_others(world, monkeypatch):
    world.publish(straight(), id=1)
    world.publish(straight(), id=2)
    world.event()
    advance = engine._advance

    def lost(db, instance_id, organisation_id):
        if instance_id == 1:
            raise ConnectionError(SECRET)
        return advance(db, instance_id, organisation_id)

    monkeypatch.setattr(engine, "_advance", lost)
    lines = []
    sink = logger.add(lines.append, format="{message}")
    # counted, not raised: the job would be run again from the start
    assert world.run() == ran(steps=1, completed=1, broken=1)
    logger.remove(sink)
    assert "workflow instance 1 couldn't be saved: ConnectionError" in str(lines) and SECRET not in str(lines)
    assert [i.status for i in world.instances] == ["running", "completed"]
    monkeypatch.setattr(engine, "_advance", advance)
    assert world.run() == ran(steps=1, completed=1)


def test_a_failed_step_takes_the_review_status_back_too(world, monkeypatch):
    """The response is a row here, and the step's session holds it."""
    names = [c.name for c in Submission.__table__.columns]
    with world.engine.begin() as connection:
        connection.exec_driver_sql(f"CREATE TABLE submissions (id INTEGER PRIMARY KEY, {', '.join(names[1:])})")
        connection.exec_driver_sql(
            "INSERT INTO submissions (id, form_id, organisation_id, status, answers, started_at) "
            "VALUES (500, 7, 10, 'submitted', '{}', '2026-12-24 09:00:00')"
        )

    def saved():
        with world.engine.begin() as connection:
            return connection.exec_driver_sql("SELECT review_status, reviewed_at IS NOT NULL FROM submissions").one()

    def get_submission(db, id):
        found = db.scalars(select(Submission).where(Submission.id == id)).one()
        set_committed_value(found, "form", world.form)
        return found

    monkeypatch.setattr(subs_repo, "get_submission", get_submission)
    action, seen = engine.EXECUTORS["action"], []

    def flaky(step):
        result = action(step)
        step.db.flush()
        seen.append(step.db.execute(text("SELECT review_status FROM submissions")).scalar())
        if len(seen) == 1:
            raise ConnectionError
        return result

    world.executor("action", flaky)
    world.add([_instance(world, "act")])
    world.publish(straight(REVIEW))
    assert world.run() == ran(retrying=1)
    assert seen == ["approved"] and saved() == (None, 0)
    assert world.emitted == [] and world.steps() == []
    assert [e.action for e in world.rows(AuditEvent)] == []
    world.later(minutes=1)
    assert world.run() == ran(steps=2, completed=1)
    assert saved() == ("approved", 1) and world.emitted == ["submission.status_changed"]


# --- locks and connections ---


def _instance(world, node_id):
    return WorkflowInstance(
        id=1, organisation_id=ORG, workflow_id=1, version_id=101, submission_id=500, current_node_id=node_id,
        available_at=world.now,
    )


def test_every_transaction_limits_its_waits_before_it_locks_anything(world):
    sent = []

    @sa_event.listens_for(world.engine, "before_cursor_execute")
    def running(connection, cursor, statement, parameters, context, many):
        if statement == "BEGIN":
            sent.append([])
        else:
            sent[-1].append(parameters)

    def broken(step):
        raise ConnectionError

    world.executor("notify", broken)
    world.publish(straight(tell()))
    sent.clear()
    world.event()
    engine.run([(1, ORG)])
    # the handler's, then the step's: claim, run and after the error
    assert len(sent) == 4
    limits = ("lock_timeout", "5s", 1, "idle_in_transaction_session_timeout", "30s", 1)
    for transaction in sent:
        assert transaction[0] == (str(ORG),)  # whose rows it sees
        assert tuple(transaction[1]) == limits


def lock_times_out(*args):
    raise OperationalError("SELECT ...", {}, Exception("canceling statement due to lock timeout"))


def test_a_lock_that_is_not_free_in_time_is_an_ordinary_retry(world, monkeypatch):
    world.publish(straight(tell()))
    world.event()
    with monkeypatch.context() as held:
        held.setattr(subs_repo, "lock_submission", lock_times_out)
        assert world.run() == ran(retrying=1)
    assert (world.instance.status, world.instance.attempts) == ("running", 1)
    world.later(minutes=1)
    assert world.run() == ran(steps=2, completed=1)


@pytest.mark.parametrize("then", ["goes on", "raises"])
def test_a_connection_the_server_closed_is_an_ordinary_retry(world, then):
    """As it does to one idle in a transaction for too long. The step finds
    out at its next query, or not before it is rolled back."""
    notify, tries = engine.EXECUTORS["notify"], []

    def frozen_once(step):
        result = notify(step)
        step.db.flush()
        tries.append(1)
        if len(tries) == 1:
            step.db.connection().connection.dbapi_connection.close()
            if then == "raises":
                raise ValueError
        return result

    world.executor("notify", frozen_once)
    world.publish(straight(tell()))
    world.event()
    assert world.run() == ran(retrying=1)
    one = world.instance
    assert (one.status, one.current_node_id, one.attempts) == ("running", "tell", 1) and world.told == []
    world.worked_as.clear()
    world.later(minutes=1)
    assert world.run() == ran(steps=2, completed=1)
    assert len(world.told) == 1 and set(world.worked_as) == {str(ORG)}


# --- workers that stop ---


def test_a_killed_workers_step_is_done_by_another_after_its_lease(world):
    tries = []
    notify = engine.EXECUTORS["notify"]

    def dies_once(step):
        result = notify(step)
        step.db.flush()
        tries.append(step.instance.attempts)
        if len(tries) == 1:
            raise Killed
        return result

    world.executor("notify", dies_once)
    world.publish(straight(tell()))
    world.event()
    with pytest.raises(Killed):
        world.run()
    one = world.instance
    assert (one.status, one.current_node_id, one.step_number, one.attempts) == ("running", "tell", 0, 1)
    assert world.told == [] and world.steps() == []

    world.later(seconds=Env.WORKFLOWS_LEASE_SECONDS - 1)
    assert world.run() == COUNTS  # it may still be at it
    world.later(seconds=1)
    assert world.run() == ran(steps=2, completed=1)
    assert tries == [1, 2] and len(world.told) == 1 and world.steps() == ["tell", "done"]


def test_a_step_that_keeps_killing_the_worker_is_given_up_on(world):
    tries = []

    def dies(step):
        tries.append(1)
        raise Killed

    world.executor("notify", dies)
    world.publish(straight(tell()))
    world.event()
    for _ in range(Env.WORKFLOWS_MAX_ATTEMPTS):
        with pytest.raises(Killed):
            world.run()
        world.later(seconds=Env.WORKFLOWS_LEASE_SECONDS)
    assert world.run() == ran(failed=1)
    assert len(tries) == Env.WORKFLOWS_MAX_ATTEMPTS
    failed_with(world, "worker_stopped", "tell")


def between_claim_and_step(monkeypatch, act):
    """Runs `act` once, after a worker's claim is saved and before it runs
    the node."""
    lock, todo = engine.repository.lock_claimed_instance, [act]

    def locked(db, *args, **claim):
        if todo:
            todo.pop()()
        return lock(db, *args, **claim)

    monkeypatch.setattr(engine.repository, "lock_claimed_instance", locked)


def test_a_live_claim_is_not_taken_even_by_a_worker_that_listed_it_before(world, monkeypatch):
    world.publish(straight(tell()))
    world.event()
    second = []
    between_claim_and_step(monkeypatch, lambda: second.append(engine.run([(1, ORG)])))
    assert world.run() == ran(steps=2, completed=1)
    assert second == [ran(skipped=1)]
    assert len(world.told) == 1


def test_a_worker_that_stalled_leaves_the_step_to_the_one_that_took_it(world, monkeypatch):
    world.publish(straight(tell()))
    world.event()
    second = []

    def stall():
        world.later(seconds=Env.WORKFLOWS_LEASE_SECONDS)
        second.append(world.run())

    between_claim_and_step(monkeypatch, stall)
    assert engine.run([(1, ORG)]) == ran(skipped=1)
    assert second == [ran(steps=2, completed=1)]
    assert len(world.told) == 1 and world.steps() == ["tell", "done"]


# --- versions and responses that change ---


def test_an_instance_stays_on_the_version_it_started_with(world):
    world.publish(straight(tell(id="old")))
    world.event()
    world.publish(straight(tell(id="new")), number=2)
    world.retire()
    assert world.run()["completed"] == 1
    assert world.steps() == ["old", "done"]
    assert {e.data["version"] for e in world.log()} == {1}


def test_a_response_deleted_midway_takes_its_instance_along(world, monkeypatch):
    def delete():
        with world.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM workflow_instances")  # as the foreign key does

    world.publish(straight(tell()))
    world.event()
    between_claim_and_step(monkeypatch, delete)
    assert world.run() == ran(skipped=1)
    assert world.told == [] and world.steps() == []


def test_a_response_that_cannot_be_read_fails_the_step(world):
    world.publish(straight(tell()))
    world.event()
    del world.submissions[500]
    assert world.run() == ran(failed=1)
    failed_with(world, "submission_missing", "tell")


# --- organisations ---


def test_every_session_enters_the_instances_organisation(world):
    world.publish(straight(tell()), id=1)
    world.publish(straight(tell()), id=2, organisation_id=OTHER)
    world.event()
    # another organisation's instance about a response of this one
    world.add([WorkflowInstance(
        id=2, organisation_id=OTHER, workflow_id=2, version_id=201, submission_id=500, current_node_id="tell",
        available_at=world.now,
    )])
    world.sessions.clear()
    world.worked_as.clear()
    world.run()
    assert world.sessions == [ORG, OTHER]
    assert set(world.worked_as) == {str(ORG), str(OTHER)}
    first, second = world.instances
    assert first.status == "completed"
    # the response was never read for the other organisation
    assert (second.status, second.error) == ("failed", "submission_missing")
    assert all(e.organisation_id == (ORG if e.entity_id == 1 else OTHER) for e in world.log())


def test_an_instance_of_another_organisation_is_not_found(world):
    world.publish(straight())
    world.event()
    assert engine.run([(1, OTHER)]) == ran(skipped=1)
    assert world.instance.status == "running" and world.instance.attempts == 0


def test_nothing_commits_inside_a_step(world):
    """Two commits per step, the claim's and the step's, whatever it does."""
    world.publish(straight(REVIEW, tell()))
    world.event()
    commits, inside, during = [], [], []

    @sa_event.listens_for(Session, "after_commit")
    def committed(session):
        commits.append(1)
        during.extend(inside)

    run_node = engine._run_node

    def watched(db, instance):
        inside.append(instance.current_node_id)
        run_node(db, instance)
        db.flush()
        inside.clear()

    world.monkeypatch.setattr(engine, "_run_node", watched)
    try:
        engine.run([(1, ORG)])
    finally:
        sa_event.remove(Session, "after_commit", committed)
    assert world.instance.step_number == 3
    assert during == [] and len(commits) == 6


# --- the audit log ---


def test_the_log_tells_what_happened_without_an_answer(world):
    world.publish(document(
        node("c", "condition", branches=[{"id": "long", "when": {">": [{"var": "q.days"}, 3]}}]),
        tell(params={"title": {"var": "fields.why"}, "body": {"var": "q.why"}}), REVIEW,
        node("ok", "end", outcome="approved"),
        links=[("t", "next", "c"), ("c", "long", "tell"), ("c", "default", "ok"), ("tell", "next", "act"),
               ("act", "next", "ok")],
    ))
    world.event(id=77)
    world.change(decisions={"mgr": {"outcome": "rejected", "by": 3, "comment": SECRET}})
    world.run()
    entries = world.log()
    assert [e.action.split(".")[1] for e in entries] == ["instance_started", *["step"] * 4, "instance_finished"]
    assert all((e.actor_id, e.ip, e.entity_id, e.organisation_id) == (None, None, 1, ORG) for e in entries)
    about = {"workflow_id": 1, "version": 1, "submission_id": 500}
    assert [e.data for e in entries] == [
        {"source": "submission.submitted", **about, "event_id": 77, "node": "t", "node_type": "trigger"},
        {"source": "engine", **about, "step": 1, "node": "c", "node_type": "condition", "port": "long",
         "branch_index": 0},
        {"source": "engine", **about, "step": 2, "node": "tell", "node_type": "notify", "port": "next",
         "recipients": 1, "in_app": 1, "deliveries": 0},
        {"source": "engine", **about, "step": 3, "node": "act", "node_type": "action", "port": "next",
         "action": "submission.set_review_status", "status": "approved", "changed": True},
        {"source": "engine", **about, "step": 4, "node": "ok", "node_type": "end", "outcome": "approved"},
        {"source": "engine", **about, "outcome": "approved", "steps": 4},
    ]
    # the message has the answer, as the workflow's author wrote it to
    assert world.told[0].params == {"title": SECRET, "body": SECRET, "submission_id": 500}
    assert SECRET not in str([vars(e) for e in world.rows(AuditEvent)])


def test_a_person_can_be_named_in_the_log(world):
    """E3.5 adds decisions and reassignments through the same function."""
    world.publish(straight())
    world.event()
    with database.organisation_session(ORG) as db:
        instance = engine.repository.get_instance(db, 1, ORG)
        entry = record(db, instance, "workflow.step", actor_id=3, node="mgr", outcome="approved")
        assert (entry.actor_id, entry.entity_type, entry.data["node"]) == (3, "workflow_instance", "mgr")


def test_a_step_works_out_its_data_only_when_asked(world):
    world.publish(straight())
    world.event()
    del world.submissions[500]
    # an end node reads nothing of the response
    assert world.run() == ran(steps=1, completed=1)
