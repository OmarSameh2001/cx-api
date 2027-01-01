"""E3.4: what an event starts (modules/workflows/handlers.py), the instances
table and its queries, who may read an instance's history, what retention
takes out of it, and the job."""

from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError

import db as database
from common.db_scope import SYSTEM, organisation_of
from common.events.registry import handlers_for
from common.worker import registry
from common.worker.registry import JOBS
from config import EventsEnv, WorkflowsEnv
from db import Base
from modules.audit import repository as audit_repo
from modules.events import repository as events_repo
from modules.events import service as events_service
from modules.events.model import OutboxEvent
from modules.notifications.model import Notification, NotificationDelivery
from modules.retention import repository as retention_repo
from modules.submissions import repository as subs_repo
from modules.workflows import engine, handlers, repository
from modules.workflows import triggers
from modules.workflows.model import WorkflowInstance
from tests.conftest import employee_token
from tests.test_rls import render
from tests.workflow_world import (
    ORG, OTHER, SECRET, Killed, document, node, straight, tell, world,  # noqa: F401  (a fixture)
)

# --- what an event starts ---


def test_a_response_starts_one_instance_after_the_trigger(world):
    world.publish(straight(tell()))
    world.event(id=77)
    one = world.instance
    assert (one.organisation_id, one.workflow_id, one.version_id, one.submission_id) == (ORG, 1, 101, 500)
    assert (one.requester_id, one.unit_id, one.event_id) == (2, 40, 77)
    assert (one.status, one.current_node_id, one.step_number, one.attempts) == ("running", "tell", 0, 0)
    assert one.fields == {"days": 5, "why": SECRET} and one.passes == {"e0": 1} and one.decisions == {}
    assert world.sessions == [ORG] and set(world.worked_as) == {str(ORG)}


def test_a_replayed_event_starts_nothing(world):
    world.publish(straight())
    world.event()
    world.event()
    assert len(world.instances) == 1 and len(world.log("workflow.instance_started")) == 1
    # nor after it finished, nor after a new version was published
    world.run()
    world.publish(straight(tell()), number=2)
    world.event()
    assert world.instance.status == "completed" and world.instance.version_id == 101


def test_submitted_and_then_graded_starts_one(world):
    world.publish(straight())
    world.event("submission.submitted", id=77)
    world.event("submission.graded", id=78)
    assert world.instance.event_id == 77
    # and in the other order
    world.respond(501)
    world.event("submission.graded", id=80, submission=501)
    world.event("submission.submitted", id=79, submission=501)
    assert [i.event_id for i in world.instances] == [77, 80]


def test_each_response_and_each_workflow_has_its_own(world):
    world.publish(straight(), id=1)
    world.publish(straight(), id=2)
    world.respond(501)
    world.event()
    world.event(submission=501, id=78)
    assert [(i.workflow_id, i.submission_id) for i in world.instances] == [(1, 500), (2, 500), (1, 501), (2, 501)]


def test_a_workflow_that_cannot_start_does_not_stop_the_others(world):
    # its trigger leads nowhere: checks.py refuses this, so it stands for any fault
    world.publish(document(node("done", "end"), links=[]), id=1)
    world.publish(straight(), id=2)
    with pytest.raises(RuntimeError, match=r"^workflows not started: \{1: 'StepFailed'\}$"):
        world.event()
    assert world.instance.workflow_id == 2  # saved, though the relay will try again
    with pytest.raises(RuntimeError):
        world.event()
    assert len(world.instances) == 1


def test_a_database_failure_is_raised_without_what_it_was_saving(world, monkeypatch):
    world.publish(straight())
    with world.engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE workflow_instances")
    with pytest.raises(RuntimeError) as raised:
        world.event()
    assert "OperationalError" in str(raised.value) and SECRET not in str(raised.value)

    def lost(db, event):
        raise ConnectionError(SECRET)

    monkeypatch.setattr(triggers, "matching", lost)
    with pytest.raises(RuntimeError) as raised:
        world.event()
    assert str(raised.value) == "no workflow started: ConnectionError"
    assert raised.value.__suppress_context__


def test_the_response_is_held_before_it_is_read(world, monkeypatch):
    """One being anonymised right now is waited for: its answers are gone
    when they would be copied."""
    def lock(db, submission_id):
        assert organisation_of(db) == ORG and submission_id == 500
        world.submission.answers = {"1": "5"}

    monkeypatch.setattr(subs_repo, "lock_submission", lock)
    world.publish(straight())
    world.event()
    assert world.instance.fields == {"days": 5, "why": None}


# --- through the relay ---


@pytest.fixture
def relay(world, monkeypatch):
    """The real relay, with this handler only."""
    monkeypatch.setattr(
        events_service, "handlers_for", lambda event_type: {"workflows.start": handlers.start_workflows}
    )
    monkeypatch.setattr(events_service, "_now", lambda: world.now)

    def run():
        with database.system_session() as db:
            return events_service.relay(db)

    world.publish(straight(tell()))
    world.add([OutboxEvent(
        id=77, event_type="submission.submitted", aggregate_type="submission", aggregate_id=500,
        organisation_id=ORG, payload={}, status="pending", attempts=0, available_at=world.now,
    )])
    return run


def outbox(world):
    [event] = world.rows(OutboxEvent)
    return event.status, event.attempts


def test_a_crash_before_the_relay_notes_the_handler_starts_nothing_twice(world, relay, monkeypatch):
    def dies(db, event_id, handler):
        raise Killed

    with monkeypatch.context() as crash:
        crash.setattr(events_repo, "mark_processed", dies)
        with pytest.raises(Killed):
            relay()
    # the handler's own commit is there, the relay's note of it isn't
    assert len(world.instances) == 1 and world.rows_of("processed_events") == [] and outbox(world) == ("pending", 1)
    assert relay()["done"] == 0  # not due before its backoff
    world.later(minutes=1)
    assert relay() == {"done": 1, "retrying": 0, "failed": 0, "skipped": 0}
    assert len(world.instances) == 1 and len(world.log("workflow.instance_started")) == 1
    assert len(world.rows_of("processed_events")) == 1 and outbox(world) == ("done", 2)


@pytest.mark.parametrize("fault", ["lock", "connection"])
def test_a_lock_timeout_or_a_closed_connection_is_retried_by_the_relay(world, relay, monkeypatch, fault):
    def fails(db, submission_id):
        if fault == "connection":
            db.connection().connection.dbapi_connection.close()
        else:
            raise OperationalError("SELECT ...", {}, Exception("canceling statement due to lock timeout"))

    with monkeypatch.context() as held:
        held.setattr(subs_repo, "lock_submission", fails)
        assert relay()["retrying"] == 1
    assert world.instances == [] and outbox(world) == ("pending", 1)
    world.later(minutes=1)
    assert relay()["done"] == 1
    assert len(world.instances) == 1


# --- what is refused ---


def test_an_anonymous_response_names_no_requester(world):
    world.publish(straight(tell({"kind": "requester"}, {"kind": "manager"})))
    world.respond(501, user_id=None, employee=None, respondent_key="k")
    # one with a name, of a form made anonymous since
    world.form.settings = {"anonymous": True}
    world.event()
    world.event(submission=501, id=78)
    assert [(i.requester_id, i.unit_id) for i in world.instances] == [(None, None)] * 2
    world.run()
    assert world.told == []
    assert "requester" not in str([e.data for e in world.log()])


def test_events_of_other_organisations_or_none_start_nothing(world):
    world.publish(straight(), id=1)
    world.publish(straight(), id=2, organisation_id=OTHER)
    world.event(organisation_id=OTHER)  # about a response of ORG
    world.event(organisation_id=None)
    assert world.instances == [] and world.sessions == [OTHER]


def test_a_retired_workflow_starts_nothing_more(world):
    world.publish(straight())
    world.retire()
    world.event()
    assert world.instances == []


def test_the_handler_waits_for_each_trigger_event():
    for event_type in triggers.EVENTS:
        assert handlers_for(event_type)["workflows.start"] is handlers.start_workflows
    assert "workflows.start" not in handlers_for("submission.status_changed")


# --- the queries ---


def sql(stmt) -> str:
    return " ".join(str(stmt.compile(dialect=postgresql.dialect())).split())


class Asked:
    """A session that only writes down what it is asked."""

    def __init__(self):
        self.sent = []

    def execute(self, stmt):
        self.sent.append(sql(stmt))
        return SimpleNamespace(scalar_one_or_none=lambda: None)

    def scalars(self, stmt):
        self.sent.append(sql(stmt))
        return SimpleNamespace(one_or_none=lambda: None)


def test_the_queue_is_taken_with_skip_locked_and_the_claim_is_checked():
    db = Asked()
    repository.lock_due_instance(db, 1, ORG, now=engine._now())
    repository.lock_claimed_instance(db, 1, ORG, step_number=2, attempt=1)
    to_claim, to_run = db.sent
    for text in db.sent:
        assert "workflow_instances.organisation_id = " in text and "workflow_instances.status = " in text
    assert "available_at <= " in to_claim and to_claim.endswith("FOR UPDATE SKIP LOCKED")
    assert "step_number = " in to_run and "attempts = " in to_run and to_run.endswith("FOR UPDATE")


def test_a_second_instance_is_left_out_by_the_database():
    db = Asked()
    repository.add_instance(db, organisation_id=ORG, workflow_id=1, version_id=1, submission_id=5, current_node_id="a")
    assert "ON CONFLICT (workflow_id, submission_id) WHERE parent_id IS NULL DO NOTHING RETURNING" in db.sent[0]


def test_the_response_is_locked_before_its_instance(world, monkeypatch):
    """The order in which deleting or anonymising a response takes them."""
    from modules.submissions import repository as subs_repo

    order = []
    lock = repository.lock_claimed_instance
    monkeypatch.setattr(subs_repo, "lock_submission", lambda db, sid: order.append(("response", sid)))
    monkeypatch.setattr(repository, "lock_claimed_instance",
                        lambda db, id, org, **kw: order.append(("instance", id)) or lock(db, id, org, **kw))
    world.publish(straight())
    world.event()
    order.clear()  # the handler's own
    world.run()
    assert order == [("response", 500), ("instance", 1)]


def test_the_table_keeps_one_per_workflow_and_goes_with_its_response():
    table = Base.metadata.tables["workflow_instances"]
    [unique] = [i for i in table.indexes if i.name == "uq_workflow_instances_workflow_submission"]
    assert unique.unique and [c.name for c in unique.columns] == ["workflow_id", "submission_id"]
    # another workflow may run it several times for one response (E4.1)
    assert str(unique.dialect_options["postgresql"]["where"]) == "parent_id IS NULL"
    # its own organisation's workflow and parent, and a version of that workflow
    pairs = {
        tuple((e.parent.name, e.target_fullname) for e in fk.elements)
        for fk in table.foreign_key_constraints if len(fk.elements) > 1
    }
    assert pairs == {
        (("workflow_id", "workflows.id"), ("organisation_id", "workflows.organisation_id")),
        (("version_id", "workflow_versions.id"), ("workflow_id", "workflow_versions.workflow_id")),
        (("parent_id", "workflow_instances.id"), ("organisation_id", "workflow_instances.organisation_id")),
    }
    rules = {fk.parent.name: fk.ondelete for fk in table.foreign_keys}
    assert rules == {
        "organisation_id": "CASCADE", "workflow_id": "CASCADE", "version_id": "CASCADE", "submission_id": "CASCADE",
        "requester_id": "SET NULL", "unit_id": "SET NULL", "parent_id": "CASCADE",
    }
    # each of those looks its rows up by an index
    leading = {next(iter(i.columns)).name for i in table.indexes} | {"parent_id"}  # by its unique key
    assert set(rules) <= leading


def test_the_migration_adds_the_keys_and_takes_them_away():
    up, down = render("upgrade", "0d1e2f3a4b5c", "1e2f3a4b5c6d"), render("downgrade", "1e2f3a4b5c6d", "0d1e2f3a4b5c")
    for table, name, columns in (
        ("workflows", "uq_workflows_id_organisation", "id, organisation_id"),
        ("workflow_versions", "uq_workflow_versions_id_workflow", "id, workflow_id"),
    ):
        added = f"ALTER TABLE {table} ADD CONSTRAINT {name} UNIQUE ({columns});"
        assert up.index(added) < up.index("CREATE TABLE workflow_instances")
        # once nothing points at it
        assert down.index("DROP TABLE workflow_instances;") < down.index(f"ALTER TABLE {table} DROP CONSTRAINT {name};")
    assert ("FOREIGN KEY(version_id, workflow_id) REFERENCES workflow_versions (id, workflow_id) ON DELETE CASCADE") in up
    assert ("FOREIGN KEY(workflow_id, organisation_id) REFERENCES workflows (id, organisation_id) ON DELETE CASCADE") in up
    # erasing a customer runs as cx_app
    assert "GRANT DELETE ON public.notifications TO cx_app;" in up
    assert "REVOKE DELETE ON public.notifications FROM cx_app;" in down


# --- its history ---


def test_the_history_needs_workflows_read_and_the_own_organisation(client, monkeypatch):
    own = WorkflowInstance(id=5, organisation_id=ORG)
    monkeypatch.setattr(
        repository, "get_instance", lambda db, id, organisation_id: own if (id, organisation_id) == (5, ORG) else None
    )
    asked = []
    monkeypatch.setattr(audit_repo, "list_events", lambda db, **kw: asked.append(kw) or ([], None))
    monkeypatch.setattr(audit_repo, "names", lambda db, **kw: {})
    url = "/audit/records/workflow_instance/5"
    reader = employee_token(organisation_id=ORG, permissions=["workflows:read"])
    assert client.get(url, headers=reader).status_code == 200
    assert (asked[0]["organisation_id"], asked[0]["entity_type"], asked[0]["entity_id"]) == (ORG, "workflow_instance", 5)
    assert client.get(url, headers=employee_token(organisation_id=ORG)).status_code == 403
    other = client.get(url, headers=employee_token(organisation_id=OTHER, is_admin=True))
    assert other.status_code == 404 and other.json()["error"] == "workflows.instance_not_found"
    assert len(asked) == 1


# --- retention ---


def test_retention_takes_the_answers_the_comments_and_who_decided_out(world):
    world.publish(straight())
    world.respond(501)
    world.event()
    world.event(submission=501, id=78)
    decided = {"mgr": {"outcome": "rejected", "by": 3, "comment": SECRET, "at": "2026-12-24T09:00:00Z"}}
    world.change(1, decisions=decided)
    world.change(2, decisions=decided)
    with database.SystemSession() as db:
        retention_repo.clear_workflow_data(db, organisation_id=OTHER, submission_ids=[500])
        db.commit()
    assert world.instances[0].fields["why"] == SECRET
    with database.SystemSession() as db:
        retention_repo.clear_workflow_data(db, organisation_id=ORG, submission_ids=[500])
        db.commit()
    cleared, kept = world.instances
    assert cleared.fields == {}
    assert cleared.decisions == {"mgr": {"outcome": "rejected", "at": "2026-12-24T09:00:00Z"}}
    assert kept.fields["why"] == SECRET and kept.decisions == decided


def test_retention_deletes_the_messages_about_these_responses_only(world):
    world.publish(straight(tell(params={"title": {"var": "q.why"}})))
    world.respond(501)
    world.event()
    world.event(submission=501, id=78)
    world.run()

    def row(model, id, organisation_id, **params):
        return model(id=id, organisation_id=organisation_id, template="system.message", params=params or None)

    world.add([
        row(Notification, 90, OTHER, submission_id=500), row(Notification, 91, ORG), row(Notification, 92, ORG, title="500"),
        row(Notification, 93, ORG, submission_id="not a number"),
        *(row(NotificationDelivery, id, org, submission_id=about) for id, org, about in (
            (1, ORG, 500), (2, ORG, 501), (3, OTHER, 500))),
    ])
    with database.SystemSession() as db:
        retention_repo.delete_workflow_messages(db, organisation_id=ORG, submission_ids=[500])
        retention_repo.delete_workflow_messages(db, organisation_id=ORG, submission_ids=[])
        db.commit()
    kept = {n.id: n.params for n in world.told}
    assert len(kept) == 5 and set(kept) >= {90, 91, 92, 93}
    assert [p["submission_id"] for id, p in kept.items() if id < 90] == [501]
    assert [d.id for d in world.rows(NotificationDelivery)] == [2, 3]


def test_the_message_is_found_by_its_response_on_postgres():
    db = Asked()
    retention_repo.delete_workflow_messages(db, organisation_id=ORG, submission_ids=[500])
    assert [s.split(" WHERE ")[0] for s in db.sent] == [
        "DELETE FROM notification_deliveries", "DELETE FROM notifications",
    ]
    for statement in db.sent:
        assert ".organisation_id = " in statement
        assert "CAST((" in statement and "params ->> " in statement and "AS VARCHAR) IN" in statement


# --- the job ---


def test_the_job_runs_right_after_the_relay_as_often():
    names = list(JOBS)
    assert names[names.index("events.relay") + 1] == "workflows.run"
    assert JOBS["workflows.run"].every_seconds == WorkflowsEnv.WORKFLOWS_RUN_SECONDS == EventsEnv.EVENTS_RELAY_SECONDS


def test_the_system_session_only_finds_what_is_due(monkeypatch):
    used = []

    def due(db):
        used.append((db.info.get(SYSTEM), organisation_of(db)))
        return [(1, ORG)]

    monkeypatch.setattr(engine, "due", due)
    monkeypatch.setattr(engine, "run", lambda instances: used.append(instances) or {"steps": 1})
    assert registry.run_workflows() == {"steps": 1}
    assert used == [(True, None), [(1, ORG)]]


def test_only_what_is_due_is_found_longest_due_first(world):
    world.publish(straight())
    for i in (501, 502, 503):
        world.respond(i)
        world.event(submission=i, id=i)
    world.change(1, available_at=world.now.replace(hour=8))
    world.change(2, available_at=world.now.replace(hour=10))
    world.change(3, available_at=world.now.replace(hour=7))
    with database.system_session() as db:
        assert engine.due(db) == [(3, ORG), (1, ORG)]
    world.change(3, status="waiting")
    with database.system_session() as db:
        assert engine.due(db) == [(1, ORG)]
