"""What the workflow engine's tests run on (E3.4, E4.1): the real sessions, engine and handler,
on an in-memory SQLite that holds the tables they write, with a clock and a
few people. Rows are really rolled back, and really saved, so a test can kill
a worker or let a step fail and look at what is left.

SQLite has no row locks and no row-level security: test_workflow_instances_e34
reads the SQL for the first, and each session's organisation is written down
here (`World.worked_as`) for the second.
"""

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.pool import QueuePool

import db as database
from common.db_scope import SYSTEM, organisation_of
from config import FormsEnv
from modules.audit.model import AuditEvent
from modules.delegations.model import TaskDelegation
from modules.employees import repository as employees_repo
from modules.employees.model import Employee
from modules.events.model import OutboxEvent
from modules.forms.model import FormField
from modules.notifications import repository as notifications_repo
from modules.notifications.model import Notification
from modules.results import repository as results_repo
from modules.submissions import repository as subs_repo
from modules.units import repository as units_repo
from modules.units.model import Unit
from modules.workflow_tasks.model import WorkflowTask
from modules.workflows import deadlines, engine, handlers, returns, sub_workflows, waits
from modules.workflows.model import Workflow, WorkflowInstance, WorkflowVersion
from tests.conftest import make_form, make_submission, republish
from tests.rows import jsonb_exists_any, jsonb_extract_path_text, jsonb_set

ORG, OTHER = 10, 20
# an answer that must never leave the response, but for the message it is put in
SECRET = "Zanzibar"

_TABLES = """
CREATE TABLE organisations (id INTEGER PRIMARY KEY, subscription_end DATE);
CREATE TABLE workflows (
    id INTEGER PRIMARY KEY, organisation_id INTEGER, name TEXT, description TEXT, status TEXT, draft TEXT,
    current_version_id INTEGER, created_by INTEGER, created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE workflow_versions (
    id INTEGER PRIMARY KEY, workflow_id INTEGER, number INTEGER, document TEXT,
    published_at DATETIME DEFAULT CURRENT_TIMESTAMP, published_by INTEGER
);
CREATE TABLE workflow_instances ( chain_seq INTEGER, chain_hash TEXT, chain_checked_at TIMESTAMP,
    id INTEGER PRIMARY KEY, organisation_id INTEGER NOT NULL, workflow_id INTEGER NOT NULL,
    version_id INTEGER NOT NULL, submission_id INTEGER, requester_id INTEGER, unit_id INTEGER, event_id INTEGER,
    status TEXT NOT NULL DEFAULT 'running', outcome TEXT, current_node_id TEXT NOT NULL,
    fields TEXT NOT NULL DEFAULT '{}', decisions TEXT NOT NULL DEFAULT '{}', passes TEXT NOT NULL DEFAULT '{}',
    route TEXT NOT NULL DEFAULT '[]', round INTEGER,
    step_number INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
    available_at DATETIME NOT NULL DEFAULT '2026-01-01 00:00:00.000000', error TEXT, error_node_id TEXT,
    started_at DATETIME DEFAULT CURRENT_TIMESTAMP, finished_at DATETIME, updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    wake_at DATETIME, parent_id INTEGER, parent_step INTEGER, depth INTEGER NOT NULL DEFAULT 0,
    UNIQUE (parent_id, parent_step)
);
CREATE UNIQUE INDEX uq_workflow_instances_workflow_submission ON workflow_instances (workflow_id, submission_id)
    WHERE parent_id IS NULL;
CREATE TABLE workflow_tasks (
    id INTEGER PRIMARY KEY, organisation_id INTEGER NOT NULL, instance_id INTEGER NOT NULL, node_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '', round INTEGER NOT NULL, position INTEGER NOT NULL, kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open', assignee_id INTEGER, role_id INTEGER, unit_id INTEGER,
    trace TEXT NOT NULL DEFAULT '{}', outcome TEXT, comment TEXT, decided_by INTEGER, decided_at DATETIME,
    decision_key TEXT, created_at DATETIME DEFAULT CURRENT_TIMESTAMP, opened_at DATETIME, claimed_at DATETIME,
    due_at DATETIME, timer_at DATETIME, reminded_at DATETIME, overdue_at DATETIME, answer_submission_id INTEGER,
    delegated_from_id INTEGER, delegation_id INTEGER, paused_at DATETIME,
    UNIQUE (instance_id, round, position)
);
CREATE TABLE task_delegations (
    id INTEGER PRIMARY KEY, organisation_id INTEGER NOT NULL, employee_id INTEGER NOT NULL, delegate_id INTEGER NOT NULL,
    starts_at DATETIME NOT NULL, ends_at DATETIME NOT NULL, ended_at DATETIME, workflow_ids TEXT, created_by INTEGER,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE business_calendars (
    id INTEGER PRIMARY KEY, organisation_id INTEGER, unit_id INTEGER, timezone TEXT, weekend_days TEXT,
    work_start TIME, work_end TIME, holidays TEXT, created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP, UNIQUE (unit_id)
);
CREATE TABLE audit_events ( chain_seq INTEGER, prev_hash TEXT, hash TEXT,
    id INTEGER PRIMARY KEY, occurred_at DATETIME, organisation_id INTEGER, severity INTEGER, action TEXT,
    entity_type TEXT, entity_id INTEGER, actor_id INTEGER, ip TEXT, correlation_id TEXT, changes TEXT, data TEXT
);
CREATE TABLE event_outbox (
    id INTEGER PRIMARY KEY, event_type TEXT, aggregate_type TEXT, aggregate_id INTEGER, organisation_id INTEGER,
    payload TEXT, status TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0, last_error TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP, available_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    processed_at DATETIME
);
CREATE TABLE notifications (
    id INTEGER PRIMARY KEY, organisation_id INTEGER, recipient_id INTEGER, template TEXT, params TEXT, link TEXT,
    created_at DATETIME, read_at DATETIME
);
CREATE TABLE notification_deliveries (
    id INTEGER PRIMARY KEY, organisation_id INTEGER, notification_id INTEGER, recipient_id INTEGER, channel TEXT,
    address TEXT, template TEXT, params TEXT, link TEXT, locale TEXT, status TEXT, attempts INTEGER,
    next_attempt_at DATETIME, provider TEXT, provider_message_id TEXT, last_error TEXT, created_at DATETIME,
    sent_at DATETIME
);
CREATE TABLE data_tables (
    id INTEGER PRIMARY KEY, organisation_id INTEGER, name TEXT, description TEXT, definition TEXT, created_by INTEGER,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP, updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE data_table_rows (
    id INTEGER PRIMARY KEY, organisation_id INTEGER, table_id INTEGER REFERENCES data_tables ON DELETE CASCADE,
    data TEXT, created_by INTEGER, updated_by INTEGER, created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE workflow_table_rows (
    id INTEGER PRIMARY KEY, organisation_id INTEGER NOT NULL,
    instance_id INTEGER NOT NULL REFERENCES workflow_instances ON DELETE CASCADE, node_id TEXT NOT NULL,
    root_id INTEGER NOT NULL, path TEXT NOT NULL, table_id INTEGER NOT NULL REFERENCES data_tables ON DELETE CASCADE,
    row_id INTEGER NOT NULL REFERENCES data_table_rows ON DELETE CASCADE, created BOOLEAN NOT NULL,
    step_number INTEGER NOT NULL, is_current BOOLEAN NOT NULL, UNIQUE (root_id, path, row_id)
);
CREATE UNIQUE INDEX uq_workflow_table_rows_created ON workflow_table_rows (root_id, path, table_id) WHERE created;
CREATE TABLE workflow_sources (
    id INTEGER PRIMARY KEY, organisation_id INTEGER NOT NULL,
    table_row_id INTEGER REFERENCES workflow_table_rows ON DELETE CASCADE,
    instance_id INTEGER REFERENCES workflow_instances ON DELETE CASCADE, name TEXT, submission_id INTEGER NOT NULL,
    CHECK ((table_row_id IS NULL) <> (instance_id IS NULL))
);
CREATE TABLE processed_events (
    event_id INTEGER, handler TEXT, processed_at DATETIME DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (event_id, handler)
);
"""


class Killed(BaseException):
    """The process dies here: nothing after it runs."""


def node(id, type, **config):
    return {"id": id, "type": type, "config": config}


def document(*nodes, links, form_id=7, events=("submission.submitted", "submission.graded"), **trigger):
    """A document whose trigger "t" leads on through `links`: (source, port,
    target) or (source, port, target, max_passes), as edges e0, e1..."""
    trigger = {"fields": {"days": {"var": "q.days"}, "why": {"var": "q.why"}}, **trigger}
    return {
        "schema": "workflow/1.0",
        "nodes": [node("t", "trigger", form_id=form_id, events=list(events), **trigger), *nodes],
        "edges": [
            {"id": f"e{i}", "source": link[0], "port": link[1], "target": link[2],
             "max_passes": link[3] if len(link) > 3 else None}
            for i, link in enumerate(links)
        ],
    }


def straight(*nodes):
    """trigger -> each node in turn -> an end node."""
    names = ["t", *(n["id"] for n in nodes), "done"]
    return document(*nodes, node("done", "end"), links=[(a, "next", b) for a, b in zip(names, names[1:])])


REVIEW = node("act", "action", run={"action": "submission.set_review_status", "status": "approved"})


def tell(*recipients, id="tell", **config):
    return node(id, "notify", **{
        "recipients": list(recipients) or [{"kind": "requester"}], "template": "system.message",
        "params": {"title": "Leave", "body": "Decided"}, **config,
    })


class World:
    def __init__(self, monkeypatch, sql_engine, worked_as):
        self.monkeypatch, self.engine = monkeypatch, sql_engine
        self.now = datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc)
        self.sessions = []  # the organisation each ordinary session was opened for
        self.worked_as = worked_as  # the organisation the database was told, per transaction
        self.form = make_form(published=False, type="questionnaire", sections=None, settings={}, created_by=9)
        self.form.fields = [
            FormField(id=i, key=key, question=key, type=type, order=i, is_required=False, score_weight=0.0)
            for i, (key, type) in enumerate([("days", "number"), ("why", "long_text")], start=1)
        ]
        republish(self.form)
        self.people = {
            2: Employee(id=2, organisation_id=ORG, unit_id=40, role_id=6, manager_id=3, is_active=True),
            3: Employee(id=3, organisation_id=ORG, unit_id=40, role_id=5, manager_id=4, is_active=True),
            4: Employee(id=4, organisation_id=ORG, unit_id=50, role_id=5, is_active=True),
            5: Employee(id=5, organisation_id=ORG, unit_id=50, role_id=6, is_active=False),
            90: Employee(id=90, organisation_id=OTHER, unit_id=60, role_id=6, is_active=True),
        }
        self.units = {
            40: Unit(id=40, organisation_id=ORG, name="Engineering", type="department", head_employee_id=3),
            50: Unit(id=50, organisation_id=ORG, name="Mall", type="branch", head_employee_id=5),
            60: Unit(id=60, organisation_id=OTHER, name="Theirs", type="branch", head_employee_id=90),
        }
        self.admins = []  # who hears of a run that stopped, whoever published it apart
        self.submissions = {}
        self.submission = self.respond(500)

    # --- rows ---

    def respond(self, id, days="5", **overrides):
        overrides = {"user_id": 2, "employee": self.people[2], **overrides}
        made = make_submission(self.form, id=id, status="submitted", answers={"1": days, "2": SECRET}, **overrides)
        self.submissions[id] = made
        return made

    def add(self, rows):
        with database.SystemSession() as db:
            db.add_all(rows)
            db.commit()

    def publish(self, doc, id=1, *, number=1, organisation_id=ORG):
        """Makes `doc` the live version of workflow `id`, new or not."""
        version = id * 100 + number
        self.add([WorkflowVersion(id=version, workflow_id=id, number=number, document=doc)])
        with database.SystemSession() as db:
            workflow = db.get(Workflow, id)
            if workflow is None:
                workflow = Workflow(id=id, organisation_id=organisation_id, name=f"W{id}", draft={})
                db.add(workflow)
            workflow.status, workflow.current_version_id = "live", version
            db.commit()

    def retire(self, id=1):
        with database.SystemSession() as db:
            db.get(Workflow, id).status = "retired"
            db.commit()

    def change(self, instance_id=1, **values):
        with database.SystemSession() as db:
            row = db.get(WorkflowInstance, instance_id)
            for name, value in values.items():
                setattr(row, name, value)
            db.commit()

    def rows(self, model):
        with database.SystemSession() as db:
            found = db.scalars(select(model).order_by(model.id)).all()
            return [SimpleNamespace(**{c.key: getattr(r, c.key) for c in model.__table__.columns}) for r in found]

    def rows_of(self, table):
        with self.engine.begin() as connection:
            return connection.exec_driver_sql(f"SELECT * FROM {table}").all()

    @property
    def instances(self):
        return self.rows(WorkflowInstance)

    @property
    def instance(self):
        [one] = self.instances
        return one

    def log(self, action=None):
        """The instances' audit entries, oldest first."""
        return [r for r in self.rows(AuditEvent) if r.entity_type == "workflow_instance" and action in (None, r.action)]

    def steps(self, instance_id=1):
        """The nodes it has run, in order."""
        return [r.data["node"] for r in self.log("workflow.step") if r.entity_id == instance_id]

    @property
    def told(self):
        return self.rows(Notification)

    @property
    def emitted(self):
        """What the steps themselves said: that one was finished (T4.7.6) is in `announced`."""
        return [e.event_type for e in self.rows(OutboxEvent) if e.event_type != "workflow.step_finished"]

    @property
    def announced(self):
        return [e for e in self.rows(OutboxEvent) if e.event_type == "workflow.step_finished"]

    # --- running ---

    def event(self, event_type="submission.submitted", *, id=77, submission=500, organisation_id=ORG):
        handlers.start_workflows(None, OutboxEvent(
            id=id, event_type=event_type, aggregate_type="submission", aggregate_id=submission,
            organisation_id=organisation_id, payload={},
        ))

    def run(self):
        """One run of the job, by a worker of its own."""
        with database.system_session() as db:
            due = engine.due(db)
        return engine.run(due)

    def later(self, **delta):
        self.now += timedelta(**delta)

    def executor(self, node_type, fn):
        self.monkeypatch.setitem(engine.EXECUTORS, node_type, fn)


def form_of_node(document, path, names):
    """The one path that is asked for: the form of a step (workflow_tasks.repository._told)."""
    assert path == "$.nodes[*] ? (@.id == $node).config.form_id"
    found = [n for n in json.loads(document)["nodes"] if n["id"] == json.loads(names)["node"]]
    return found[0].get("config", {}).get("form_id") if found else None


def _in_utc(row, *_):
    """SQLite forgets the timezone, which Postgres doesn't."""
    for name, value in vars(row).copy().items():
        if isinstance(value, datetime) and value.tzinfo is None:
            set_committed_value(row, name, value.replace(tzinfo=timezone.utc))


@contextmanager
def _sqlite():
    uri = f"file:{uuid.uuid4().hex}?mode=memory&cache=shared"
    keep = sqlite3.connect(uri, uri=True)  # the database lasts as long as a connection to it
    keep.executescript(_TABLES)
    # a connection per open session: two sessions are two workers
    sql_engine = create_engine(f"sqlite:///{uri}&uri=true", poolclass=QueuePool, connect_args={"check_same_thread": False})
    try:
        yield sql_engine
    finally:
        sql_engine.dispose()
        keep.close()


@pytest.fixture
def world(monkeypatch):
    ordinary = database.SessionLocal
    system = sessionmaker(autoflush=False, class_=Session, info={SYSTEM: True})  # without its hook, as it has no need
    with _sqlite() as sql_engine:
        told = []

        def set_config(name, value, local):
            assert local  # for this transaction only
            if name == "cx.organisation_id":
                told.append(value)
            return value

        @event.listens_for(sql_engine, "connect")
        def connected(raw, record):
            raw.isolation_level = None  # BEGIN is sent below, so savepoints work
            raw.execute("PRAGMA foreign_keys = ON")
            raw.create_function("set_config", 3, set_config)
            for lock in ("pg_advisory_xact_lock", "pg_advisory_xact_lock_shared"):  # one writer at a time as it is
                raw.create_function(lock, 1, lambda key: None)
            raw.create_function("jsonb_extract_path_text", -1, jsonb_extract_path_text)
            raw.create_function("jsonb_set", 3, jsonb_set)
            raw.create_function("jsonb_exists_any", 2, jsonb_exists_any)
            raw.create_function("jsonb_build_object", 2, lambda key, value: json.dumps({key: value}))
            raw.create_function("jsonb_path_query_first", 3, form_of_node)
            raw.create_function("string_to_array", 2, lambda text, between: text)
            raw.create_function("date_trunc", 2, lambda unit, at: f"{at[:10]} 00:00:00.000000")  # the day

        @event.listens_for(sql_engine, "begin")
        def begun(connection):
            connection.exec_driver_sql("BEGIN")

        monkeypatch.setattr(database, "SessionLocal", lambda: ordinary(bind=sql_engine))
        monkeypatch.setattr(database, "SystemSession", lambda: system(bind=sql_engine))
        world = World(monkeypatch, sql_engine, told)

        open_session = database.organisation_session

        @contextmanager
        def opened(organisation_id):
            world.sessions.append(organisation_id)
            with open_session(organisation_id) as db:
                assert not db.info.get(SYSTEM)
                yield db

        monkeypatch.setattr(database, "organisation_session", opened)
        # its clock stands before the moment senders are told why
        monkeypatch.setattr(FormsEnv, "SENDER_READS_REASONS_FROM", datetime(2026, 12, 1, tzinfo=timezone.utc))
        monkeypatch.setattr(engine, "_now", lambda: world.now)
        for module in (deadlines, returns, sub_workflows, waits):
            monkeypatch.setattr(module, "_now", lambda: world.now)

        def visible(db, row):
            """What row-level security would leave of it."""
            return row if row is not None and organisation_of(db) in (None, _organisation(row)) else None

        def active(db, ids, organisation_id):
            assert organisation_of(db) == organisation_id
            people = [world.people.get(i) for i in ids]
            return [p for p in people if p is not None and p.organisation_id == organisation_id and p.is_active]

        def chain(db, employee_id, organisation_id):
            found, at = [], world.people[employee_id].manager_id
            while at is not None:
                found.append(at)
                at = world.people[at].manager_id
            return found

        monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: visible(db, world.submissions.get(sid)))
        monkeypatch.setattr(results_repo, "unit_of_values", lambda db, sid: 40)
        monkeypatch.setattr(units_repo, "get_unit", lambda db, uid: visible(db, world.units.get(uid)))
        monkeypatch.setattr(employees_repo, "management_chain_ids", chain)
        monkeypatch.setattr(
            employees_repo, "active_ids_in_organisation",
            lambda db, ids, organisation_id: {p.id for p in active(db, ids, organisation_id)},
        )
        monkeypatch.setattr(
            employees_repo, "active_ids_with_role",
            lambda db, *, role_id, unit_id, organisation_id: [
                p.id for p in active(db, list(world.people), organisation_id)
                if p.role_id == role_id and p.unit_id == unit_id
            ],
        )
        monkeypatch.setattr(
            employees_repo, "ids_who_mend_workflows",
            lambda db, organisation_id, *, published_by: sorted({
                p.id for p in active(db, [*world.admins, published_by], organisation_id)
            }),
        )
        monkeypatch.setattr(
            notifications_repo, "recipients",
            lambda db, *, organisation_id, employee_ids: active(db, employee_ids, organisation_id),
        )
        kept = [(model, loaded) for model in (WorkflowTask, WorkflowInstance, TaskDelegation) for loaded in ("load", "refresh")]
        for model, loaded in kept:
            event.listen(model, loaded, _in_utc)
        yield world
        for model, loaded in kept:
            event.remove(model, loaded, _in_utc)


def _organisation(row):
    return row.form.organisation_id if hasattr(row, "form") else row.organisation_id
