"""Which organisation a database session works for (common/db_scope.py), and
who may open a session that sees every organisation (db.system_session).

The hooks run on real SQLAlchemy sessions against an in-memory SQLite that
stands in for Postgres's set_config: like the real one, a transaction-local
setting ends with its transaction, and rolling back a savepoint undoes what
was set inside it.
"""

import importlib
import pathlib
import re
import threading
import uuid
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, event, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import registry
from sqlalchemy.pool import QueuePool

import db as database
import main
from common import db_scope, request_context
from common.db_scope import enter_organisation, organisation_of, organisation_scope
from common.decorator.platform_admin import db_for_caller, platform_admin_db
from common.errors import AppError
from common.middleware.authentication import AuthenticationMiddleware
from common.middleware.request_context import RequestContextMiddleware
from modules.auth.dto import EmployeePrincipal
from modules.auth.route import current_employee
from modules.forms import repository as forms_repo
from modules.kiosks import repository as kiosks_repo
from tests import conftest
from tests.conftest import employee_token, make_form

# the real ones, before the conftest swaps in its own
REAL_SYSTEM_SESSION = database.SystemSession
REAL_LOOKUPS = [
    forms_repo.organisation_of_token, kiosks_repo.organisation_of_token_hash, kiosks_repo.organisation_of_code_hash,
]
ROOT = pathlib.Path(database.__file__).parent


class _Settings:
    """What one Postgres connection knows about cx.organisation_id."""

    def __init__(self):
        self.for_session = ""
        self.levels = [None]  # the transaction's value, then each savepoint's
        self.aborted = False
        self.written = []

    def set_config(self, name, value, is_local):
        if self.aborted:
            raise RuntimeError("current transaction is aborted")
        self.written.append((name, value, bool(is_local)))
        if is_local:
            self.levels[-1] = value
        else:
            self.for_session = value
        return value

    def current(self, name, missing_ok):
        return self.for_session if self.levels[-1] is None else self.levels[-1]

    def end(self):
        self.levels, self.aborted = [None], False


@pytest.fixture
def postgres():
    """An engine whose connections keep the setting as Postgres would.
    `postgres.settings` has one _Settings per connection opened."""
    engine = create_engine(
        "sqlite://", poolclass=QueuePool, pool_size=2, max_overflow=0, pool_timeout=5,
        connect_args={"check_same_thread": False},
    )
    opened = []

    @event.listens_for(engine, "connect")
    def connected(raw, record):
        settings = record.info["settings"] = _Settings()
        opened.append(settings)
        raw.isolation_level = None  # BEGIN is sent below, so savepoints work
        raw.create_function("set_config", 3, settings.set_config)
        raw.create_function("current_setting", 2, settings.current)

    def of(connection) -> _Settings:
        return connection.info["settings"]

    @event.listens_for(engine, "begin")
    def begun(connection):
        connection.exec_driver_sql("BEGIN")

    @event.listens_for(engine, "commit")
    @event.listens_for(engine, "rollback")
    def ended(connection):
        of(connection).end()

    @event.listens_for(engine, "savepoint")
    def saved(connection, name):
        of(connection).levels.append(of(connection).levels[-1])

    @event.listens_for(engine, "rollback_savepoint")
    def undone(connection, name, context):
        of(connection).levels.pop()
        of(connection).aborted = False

    @event.listens_for(engine, "release_savepoint")
    def released(connection, name, context):
        value = of(connection).levels.pop()
        of(connection).levels[-1] = value

    yield SimpleNamespace(engine=engine, settings=opened)
    engine.dispose()


@pytest.fixture
def app_session(postgres):
    """An ordinary session: the app's own sessionmaker, on the stand-in."""
    with database.SessionLocal(bind=postgres.engine) as session:
        yield session


@pytest.fixture
def system(postgres):
    with REAL_SYSTEM_SESSION(bind=postgres.engine) as session:
        yield session


@pytest.fixture
def signed_in():
    """Makes the rest of the test run as a request of this organisation."""
    tokens = []

    def start(organisation_id):
        tokens.append(request_context.start(uuid.uuid4(), "1.2.3.4"))
        request_context.set_actor(1, organisation_id)

    yield start
    for token in reversed(tokens):
        request_context.end(token)


def seen(session) -> str:
    """The organisation the database would filter by. Empty: no rows."""
    return session.execute(text("SELECT current_setting('cx.organisation_id', 1)")).scalar()


def _code(res) -> str:
    return res.json()["error"]


def written(postgres) -> list:
    return [w for settings in postgres.settings for w in settings.written]


def local(value) -> tuple:
    return ("cx.organisation_id", value, True)


# --- the start of a transaction -------------------------------------------------------


def test_a_transaction_starts_with_the_tokens_organisation(postgres, app_session, signed_in):
    signed_in(10)
    assert seen(app_session) == "10"
    assert seen(app_session) == "10"
    assert written(postgres) == [local("10")]  # once, and only for the transaction


def test_it_is_set_again_after_a_commit_and_after_a_rollback(postgres, app_session, signed_in):
    signed_in(10)
    seen(app_session)
    app_session.commit()
    assert seen(app_session) == "10"
    app_session.rollback()
    assert seen(app_session) == "10"
    assert written(postgres) == [local("10")] * 3


def test_with_no_organisation_nothing_matches(postgres, app_session):
    assert seen(app_session) == ""
    assert {value for _, value, _ in written(postgres)} <= {""}


def test_a_setting_left_on_a_pooled_connection_is_not_trusted(postgres, app_session):
    with postgres.engine.connect() as connection:
        connection.info["settings"].for_session = "99"  # a plain SET by somebody
    assert seen(app_session) == ""
    assert len(postgres.settings) == 1  # the same connection


def test_a_returned_connection_carries_nothing_to_the_next_session(postgres, signed_in):
    signed_in(10)
    with database.SessionLocal(bind=postgres.engine) as first:
        assert seen(first) == "10"
    request_context.set_actor(None, None)
    with database.SessionLocal(bind=postgres.engine) as second:
        assert seen(second) == ""
    with REAL_SYSTEM_SESSION(bind=postgres.engine) as third:
        assert seen(third) == ""
    assert len(postgres.settings) == 1


# --- savepoints -----------------------------------------------------------------------


def test_a_savepoint_keeps_the_organisation_without_setting_it_again(postgres, app_session, signed_in):
    signed_in(10)
    with app_session.begin_nested():  # opens the transaction too
        assert seen(app_session) == "10"
        with app_session.begin_nested():
            assert seen(app_session) == "10"
    assert seen(app_session) == "10"
    assert written(postgres) == [local("10")]


def test_a_rolled_back_savepoint_keeps_the_organisation(app_session, signed_in):
    signed_in(10)
    seen(app_session)
    with pytest.raises(ValueError):
        with app_session.begin_nested():
            raise ValueError
    assert seen(app_session) == "10"


def test_an_organisation_entered_in_a_savepoint_survives_its_rollback(app_session):
    assert seen(app_session) == ""
    with pytest.raises(ValueError):
        with app_session.begin_nested():
            seen(app_session)  # the savepoint is made by its first query
            enter_organisation(app_session, 20)
            assert seen(app_session) == "20"
            raise ValueError
    # the database forgot it with the savepoint; the session didn't
    assert seen(app_session) == "20"


@pytest.mark.parametrize("levels", [1, 2])
def test_an_organisation_entered_in_a_savepoint_survives_a_failed_flush(app_session, levels):
    """A flush that breaks a constraint rolls the savepoint back by itself,
    which SQLAlchemy reports differently from an exception in the block."""
    seen(app_session)
    app_session.execute(text("CREATE TEMP TABLE one_row (id INTEGER PRIMARY KEY)"))
    row = type("Row", (), {})
    registry().map_imperatively(row, Table("one_row", MetaData(), Column("id", Integer, primary_key=True)))

    def add(key):
        item = row()
        item.id = key
        app_session.add(item)
        app_session.flush()

    add(1)
    app_session.expunge_all()
    with pytest.raises(IntegrityError):
        with app_session.begin_nested():
            seen(app_session)
            if levels == 2:
                with app_session.begin_nested():  # entered deeper, and released
                    seen(app_session)
                    enter_organisation(app_session, 20)
            else:
                enter_organisation(app_session, 20)
            add(1)
    assert seen(app_session) == "20"


# --- entering an organisation part-way ------------------------------------------------


def test_entering_an_organisation_counts_for_the_open_transaction_and_later_ones(postgres, app_session):
    assert seen(app_session) == ""
    enter_organisation(app_session, 20)
    assert seen(app_session) == "20"
    app_session.commit()
    assert seen(app_session) == "20"
    app_session.rollback()
    assert seen(app_session) == "20"
    assert written(postgres)[-3:] == [local("20")] * 3


def test_entering_before_any_query_sets_it_once(postgres, app_session):
    enter_organisation(app_session, 20)
    enter_organisation(app_session, 20)
    assert written(postgres) == []  # no connection taken for it
    assert seen(app_session) == "20"
    assert written(postgres) == [local("20")]


def test_an_ordinary_session_never_moves_to_another_organisation(app_session, signed_in):
    signed_in(10)
    enter_organisation(app_session, 10)  # its own is fine
    with pytest.raises(RuntimeError):
        enter_organisation(app_session, 20)
    for other in (20, None):
        with pytest.raises(RuntimeError):
            with organisation_scope(app_session, other):
                pytest.fail("entered another organisation")
    assert seen(app_session) == "10"


def test_an_entered_organisation_cannot_be_swapped_either(app_session):
    enter_organisation(app_session, 20)
    with pytest.raises(RuntimeError):
        enter_organisation(app_session, 30)
    assert seen(app_session) == "20"


def test_a_jobs_session_is_refused_under_another_organisations_request(postgres, monkeypatch, signed_in):
    ordinary = database.SessionLocal
    monkeypatch.setattr(database, "SessionLocal", lambda: ordinary(bind=postgres.engine))
    signed_in(10)
    with pytest.raises(RuntimeError):
        with database.organisation_session(20):
            pytest.fail("opened for another organisation")
    assert written(postgres) == []
    with database.organisation_session(10) as session:
        assert seen(session) == "10"


# --- system sessions and loops --------------------------------------------------------


def test_a_system_session_does_not_take_the_callers_organisation(postgres, system, signed_in):
    signed_in(10)
    assert organisation_of(system) is None
    assert seen(system) == ""
    assert written(postgres) == []


def test_a_loop_over_organisations_does_not_leak(system):
    for organisation_id, end in ((10, "commit"), (20, "rollback"), (None, "commit"), (30, None), (40, "commit")):
        assert seen(system) == ""
        with organisation_scope(system, organisation_id):
            expected = str(organisation_id or "")
            assert seen(system) == expected
            if end:
                getattr(system, end)()
                assert seen(system) == expected  # the next transaction too
        assert seen(system) == ""
        assert organisation_of(system) is None


def test_an_error_in_a_loop_does_not_leak_either(system):
    for organisation_id in (10, 20):
        with pytest.raises(ValueError):
            with organisation_scope(system, organisation_id):
                assert seen(system) == str(organisation_id)
                raise ValueError
        assert seen(system) == ""


def test_a_broken_transaction_does_not_leak_or_hide_its_error(postgres, system):
    with pytest.raises(ValueError, match="the real one"):
        with organisation_scope(system, 10):
            assert seen(system) == "10"
            postgres.settings[0].aborted = True  # nothing runs until a rollback
            raise ValueError("the real one")
    assert organisation_of(system) is None
    system.rollback()
    assert seen(system) == ""


def test_entering_in_a_broken_transaction_fails_and_leaves_nothing(postgres, system):
    seen(system)
    postgres.settings[0].aborted = True
    with pytest.raises(OperationalError):
        with organisation_scope(system, 10):
            pytest.fail("entered in a broken transaction")
    system.rollback()
    assert organisation_of(system) is None
    assert seen(system) == ""


def test_scopes_go_back_to_the_one_around_them(system):
    with organisation_scope(system, 10):
        with organisation_scope(system, 20):
            assert seen(system) == "20"
        assert seen(system) == "10"
        with organisation_scope(system, None):
            assert seen(system) == ""
        assert seen(system) == "10"
    assert seen(system) == ""


def test_the_relay_works_for_each_events_organisation(system, monkeypatch):
    from modules.events import service as events

    outbox = {
        i: SimpleNamespace(id=i, event_type="demo", organisation_id=org, attempts=0, status="pending",
                           last_error=None, processed_at=None, available_at=None)
        for i, org in ((1, 10), (2, 20), (3, None), (4, 30))
    }
    locked_as, handled_as = [], []

    def lock(db, event_id, **claim):
        locked_as.append(seen(db))
        return outbox[event_id]

    def handler(db, row):
        handled_as.append((row.id, seen(db)))
        if row.id == 2:
            raise ValueError("a handler failed")

    monkeypatch.setattr(events.repository, "pending_event_ids", lambda db, now, limit: list(outbox))
    monkeypatch.setattr(events.repository, "lock_pending_event", lock)
    monkeypatch.setattr(events.repository, "processed_handlers", lambda db, event_id: set())
    monkeypatch.setattr(events.repository, "mark_processed", lambda db, event_id, name: None)
    monkeypatch.setattr(events, "handlers_for", lambda event_type: {"demo": handler})

    assert events.relay(system) == {"done": 3, "retrying": 1, "failed": 0, "skipped": 0}
    assert handled_as == [(1, "10"), (2, "20"), (3, ""), (4, "30")]
    # each one to claim it, then for its handlers, then again after a handler
    # was saved: in a new transaction, which works for the same organisation
    assert locked_as == ["", "", "10", "", "", "", "", "", "", "", "30"]
    assert seen(system) == ""


def test_the_relay_keeps_the_organisation_for_every_handler_of_an_event(system, monkeypatch):
    from modules.events import service as events

    outbox = SimpleNamespace(id=1, event_type="demo", organisation_id=10, attempts=0, status="pending",
                             last_error=None, processed_at=None, available_at=None)
    handled_as = []
    monkeypatch.setattr(events.repository, "pending_event_ids", lambda db, now, limit: [1])
    monkeypatch.setattr(events.repository, "lock_pending_event", lambda db, event_id, **claim: outbox)
    monkeypatch.setattr(events.repository, "processed_handlers", lambda db, event_id: set())
    monkeypatch.setattr(events.repository, "mark_processed", lambda db, event_id, name: None)
    monkeypatch.setattr(events, "handlers_for", lambda event_type: {
        name: lambda db, row: handled_as.append(seen(db)) for name in ("first", "second", "third")
    })
    assert events.relay(system)["done"] == 1
    assert handled_as == ["10"] * 3
    assert seen(system) == ""


def test_retention_works_for_one_organisation_at_a_time(system, monkeypatch):
    from modules.retention import service as retention

    worked_as = []

    def apply(db, organisation_id):
        worked_as.append((organisation_id, seen(db)))
        if organisation_id == 10:
            raise ValueError("this one fails")
        db.commit()
        return SimpleNamespace(model_dump=lambda: {"deleted": 1})

    monkeypatch.setattr(retention.repository, "organisation_ids_with_retention", lambda db: [10, 20])
    monkeypatch.setattr(retention, "apply_for_organisation", apply)
    monkeypatch.setattr(retention.repository, "delete_events_of_removed_responses",
                        lambda db: worked_as.append(("events", seen(db))) or 0)
    with pytest.raises(RuntimeError, match=r"\[10\]"):
        retention.apply_retention(system)
    assert worked_as == [(10, "10"), (20, "20"), ("events", "")]  # those of every organisation
    assert seen(system) == ""


@pytest.mark.parametrize("module", ["notifications", "connectors"])
def test_deliveries_work_for_each_rows_organisation(system, monkeypatch, module):
    service = importlib.import_module(f"modules.{module}.service")
    rows = [SimpleNamespace(id=i, organisation_id=org, status="sent") for i, org in ((1, 10), (2, 20))]
    worked_as = []
    monkeypatch.setattr(service.repository, "claim_due", lambda db, **kw: rows)
    monkeypatch.setattr(service, "send_one", lambda *args: worked_as.append(seen(system)))
    if module == "notifications":
        monkeypatch.setattr(service, "_tell", lambda db, row: None)
    assert service.deliver_due(system)["sent"] == 2
    assert worked_as == ["10", "20"]
    assert seen(system) == ""


# --- at the same time -----------------------------------------------------------------


def test_two_threads_do_not_see_each_others_organisation(postgres):
    together = threading.Barrier(2, timeout=10)
    results = {}

    def work(organisation_id):
        token = request_context.start(uuid.uuid4(), None)
        request_context.set_actor(1, organisation_id)
        try:
            with database.SessionLocal(bind=postgres.engine) as session:
                values = []
                for _ in range(5):
                    together.wait()  # both transactions are open at once
                    values.append(seen(session))
                    together.wait()
                    values.append(seen(session))
                    session.commit()
                results[organisation_id] = values
        finally:
            request_context.end(token)

    threads = [threading.Thread(target=work, args=(org,)) for org in (10, 20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert results == {10: ["10"] * 10, 20: ["20"] * 10}


def test_two_requests_at_once_each_get_their_tokens_organisation(postgres, monkeypatch):
    """Through the real middleware, dependency and thread pool."""
    make = database.SessionLocal
    monkeypatch.setattr(database, "SessionLocal", lambda: make(bind=postgres.engine))
    together = threading.Barrier(2, timeout=10)
    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware, public_prefixes=["/public/"])
    app.add_middleware(RequestContextMiddleware)

    @app.get("/whose")
    def whose(db=Depends(database.get_db), employee: EmployeePrincipal = Depends(current_employee)):
        first = seen(db)
        together.wait()
        db.commit()
        together.wait()
        return {"token": employee.organisation_id, "seen": [first, seen(db)]}

    @app.get("/public/whose")
    def public_whose(db=Depends(database.get_db)):
        return seen(db)

    answers = {}

    def ask(organisation_id):
        res = TestClient(app).get("/whose", headers=employee_token(organisation_id=organisation_id))
        answers[organisation_id] = res.json()

    for _ in range(3):
        threads = [threading.Thread(target=ask, args=(org,)) for org in (10, 20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        assert answers == {org: {"token": org, "seen": [str(org)] * 2} for org in (10, 20)}
        answers.clear()
    # a public route on the same connections has none, even with a token sent
    assert TestClient(app).get("/public/whose", headers=employee_token(organisation_id=10)).json() == ""


# --- who gets a system session --------------------------------------------------------

# Platform admins reach every organisation here; everyone else only their own.
MIXED = [
    ("GET", "/organisations", None),
    ("GET", "/organisations/{org_id}", None),
    ("PATCH", "/organisations/{org_id}", {"name": "New name"}),
    ("GET", "/units", None),
    ("POST", "/units", {"name": "Branch", "organisation_id": 10}),
    ("GET", "/units/{unit_id}", None),
    ("PATCH", "/units/{unit_id}", {"name": "Branch"}),
    ("DELETE", "/units/{unit_id}", None),
    ("POST", "/files/uploads", {"purpose": "org_logo", "name": "a.png", "content_type": "image/png", "size": 5}),
    ("GET", "/files/limits/{purpose}", None),
    ("PUT", "/files/limits/{purpose}", {"max_mb": 1}),
    ("DELETE", "/files/limits/{purpose}", None),
    ("GET", "/files/{file_id}", None),
    ("POST", "/files/{file_id}/complete", None),
    ("PUT", "/files/{file_id}/content", {"name": "a.png", "content_type": "image/png", "size": 5}),
    ("PATCH", "/files/{file_id}", {"name": "a.png"}),
    ("DELETE", "/files/{file_id}", None),
    ("GET", "/files/{file_id}/link", None),
    ("GET", "/audit/records/{entity_type}/{entity_id}", None),
]
PLATFORM_ONLY = [
    ("POST", "/organisations", {"name": "New"}),
    ("DELETE", "/organisations/{org_id}", None),
    ("GET", "/audit/platform-events", None),
    ("POST", "/roles/permissions/seed", None),
    ("GET", "/subscription-plans", None),
    ("POST", "/subscription-plans", None),
    ("GET", "/subscription-plans/{plan_id}", None),
    ("PATCH", "/subscription-plans/{plan_id}", {}),
    ("DELETE", "/subscription-plans/{plan_id}", None),
    # how much waits in the queues, over every organisation (T3.7.6)
    ("GET", "/jobs/health", None),
    # and everything else on the health page (M3 check)
    ("GET", "/system/health", None),
]
SIGN_IN = [
    ("POST", "/auth/employee/login"),
    ("POST", "/auth/refresh"),
    ("POST", "/auth/logout"),
    ("GET", "/auth/sso/{provider}/callback"),
    ("POST", "/passwords/forgot"),
    ("POST", "/passwords/reset"),
]
UNIT_RIGHTS = ("units:read", "units:create", "units:update", "units:delete")


def _controller_of(path: str):
    return importlib.import_module(f"modules.{path.split('/')[1]}.route")


@pytest.fixture
def given(monkeypatch):
    """The session each mixed endpoint hands on, instead of using it."""
    sessions = []

    class Recorder:
        def __getattr__(self, name):
            def call(db, *args, **kwargs):
                sessions.append(db)
                raise AppError(404, "forms.not_found")

            return call

    for path in ("/organisations", "/units", "/files", "/audit"):
        monkeypatch.setattr(_controller_of(path), "controller", Recorder())
    return sessions


@pytest.fixture
def system_opened(monkeypatch):
    """How many system sessions were opened."""
    opened = []
    open_fake = database.SystemSession

    def opening():
        opened.append(1)
        return open_fake()

    monkeypatch.setattr(database, "SystemSession", opening)
    return opened


def _call(client, method, path, body, **who):
    url = re.sub(r"\{purpose\}", "org_logo", path)
    url = re.sub(r"\{entity_type\}", "role", url)
    url = re.sub(r"\{\w+\}", "11", url)
    return client.request(method, url, json=body, headers=employee_token(permissions=UNIT_RIGHTS, **who))


@pytest.mark.parametrize("method, path, body", MIXED)
def test_only_a_platform_admin_gets_a_system_session_on_a_mixed_endpoint(
    client, db, given, system_opened, method, path, body,
):
    for who in ({}, {"is_admin": True}):
        res = _call(client, method, path, body, **who)
        assert res.status_code == 404, res.text  # reached the controller
        assert given.pop() is db
        assert system_opened == []

    res = _call(client, method, path, body, is_platform_admin=True)
    assert res.status_code == 404, res.text
    assert given.pop().info.get(db_scope.SYSTEM) is True
    assert system_opened == [1]


@pytest.mark.parametrize("method, path, body", PLATFORM_ONLY)
def test_a_platform_only_endpoint_opens_nothing_for_anyone_else(client, system_opened, method, path, body):
    res = _call(client, method, path, body, is_admin=True)
    assert res.status_code == 403 and _code(res) == "auth.platform_admin_required"
    assert system_opened == []


def _uses_a_system_session(dependant) -> bool:
    ours = (database.get_system_db, platform_admin_db, db_for_caller)
    return dependant.call in ours or any(_uses_a_system_session(d) for d in dependant.dependencies)


def test_these_are_all_the_endpoints_with_a_system_session():
    """A new one has to be added here, by someone who asked why it needs it."""
    found = {
        (method, route.path)
        for route in main.app.routes if hasattr(route, "dependant")
        for method in route.methods if _uses_a_system_session(route.dependant)
    }
    assert found == {(m, p) for m, p, _ in MIXED + PLATFORM_ONLY} | set(SIGN_IN)


def test_these_are_all_the_files_that_open_a_system_session():
    """The same for code that opens one itself."""
    names = re.compile(r"\b(?:system_session|get_system_db|SystemSession|system_engine)\b")
    found = {
        path.relative_to(ROOT).as_posix()
        for folder in ("common", "modules", "config") for path in (ROOT / folder).rglob("*.py")
        if names.search(path.read_text(encoding="utf-8"))
    }
    assert found == {
        # platform admins
        "common/decorator/platform_admin.py",
        # jobs, and the log of failed ones
        "common/worker/base_task.py", "common/worker/inline.py", "common/worker/registry.py",
        # which platform admins to tell that the worker stopped
        "modules/jobs/health.py",
        # a platform admin's health page: counted in a thread, which can't use the request's session
        "modules/system/service.py",
        # sign-in, and the emails it sends after answering
        "modules/auth/route.py", "modules/sso/route.py", "modules/passwords/route.py", "modules/passwords/service.py",
        # whose link, tablet or domain this is
        "common/middleware/custom_domain_cors.py", "modules/public_api/service.py", "modules/kiosks/service.py",
        # is it taken, anywhere: yes or no
        "modules/custom_domains/service.py", "modules/employees/service.py", "modules/imports/service.py",
    }


def test_only_db_scope_writes_the_setting():
    found = {
        path.relative_to(ROOT).as_posix()
        for folder in ("common", "modules") for path in (ROOT / folder).rglob("*.py")
        if "cx.organisation_id" in path.read_text(encoding="utf-8")
    }
    assert found == {"common/db_scope.py"}


def test_the_two_engines_are_separate_and_the_system_one_is_small():
    assert database.engine is not database.system_engine
    assert database.engine.pool is not database.system_engine.pool
    assert database.system_engine.pool.size() == 2 and database.system_engine.pool._max_overflow == 3
    # its errors are stored, so they mustn't quote what people wrote
    assert database.system_engine.hide_parameters
    # together within what Supabase's pooler allows one user
    assert sum(e.pool.size() + e.pool._max_overflow for e in (database.engine, database.system_engine)) <= 15


# --- public links ---------------------------------------------------------------------


@pytest.fixture
def entered(monkeypatch):
    """Every organisation a session enters, from the public modules."""
    from modules.kiosks import service as kiosks
    from modules.public_api import service as public_api

    organisations = []

    def enter(db, organisation_id):
        organisations.append(organisation_id)
        enter_organisation(db, organisation_id)

    monkeypatch.setattr(public_api, "enter_organisation", enter)
    monkeypatch.setattr(kiosks, "enter_organisation", enter)
    return organisations


def test_an_unknown_link_enters_no_organisation(client, db, entered, monkeypatch):
    read = []
    monkeypatch.setattr(forms_repo, "organisation_of_token", lambda db, token: None)
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda db, token: read.append(token))
    for path in ("/public/forms/nobodys", "/public/forms/a%00b"):
        res = client.get(path)
        assert res.status_code == 404 and _code(res) == "forms.not_found"
    assert entered == [] and read == [] and organisation_of(db) is None


def test_a_link_enters_its_forms_organisation_before_the_form_is_read(client, db, entered, monkeypatch):
    form = make_form(type="questionnaire", organisation_id=20)
    looked_up_by, read_as = [], []

    def lookup(db, token):
        looked_up_by.append(db.info.get(db_scope.SYSTEM))
        return 20

    def read(db, token):
        read_as.append((db.info.get(db_scope.SYSTEM), organisation_of(db)))
        return form

    monkeypatch.setattr(forms_repo, "organisation_of_token", lookup)
    monkeypatch.setattr(forms_repo, "get_form_by_token", read)
    # a signed-in employee of another organisation opening it changes nothing
    res = client.get("/public/forms/tok", headers=employee_token(organisation_id=10))
    assert res.status_code == 200, res.text
    assert looked_up_by == [True] and read_as == [(None, 20)] and entered == [20]


def test_an_unknown_tablet_or_code_enters_no_organisation(client, db, entered, monkeypatch):
    def never(*args, **kwargs):
        pytest.fail("read a kiosk for an unknown code or token")

    for name in ("organisation_of_token_hash", "organisation_of_code_hash"):
        monkeypatch.setattr(kiosks_repo, name, lambda db, hashed: None)
    for name in ("get_by_token_hash", "get_by_code_hash"):
        monkeypatch.setattr(kiosks_repo, name, never)
    res = client.get("/public/kiosk", headers={"X-Kiosk-Token": "nobodys"})
    assert res.status_code == 401 and _code(res) == "kiosks.unpaired"
    res = client.post("/public/kiosk/pair", json={"code": "ABCD2345"})
    assert res.status_code == 404 and _code(res) == "kiosks.code_invalid"
    assert entered == [] and organisation_of(db) is None


@pytest.mark.parametrize("lookup", REAL_LOOKUPS, ids=lambda f: f.__name__)
def test_the_lookup_reads_the_organisation_and_nothing_else(lookup):
    asked = []
    session = SimpleNamespace(scalar=lambda statement: asked.append(statement))
    assert lookup(session, "x") is None
    assert [c.name for c in asked[0].selected_columns] == ["organisation_id"]


# --- is it taken anywhere -------------------------------------------------------------


def test_the_uniqueness_checks_say_only_yes_or_no(monkeypatch):
    from modules.employees import service as employees
    from modules.imports import service as imports

    theirs = SimpleNamespace(id=9, organisation_id=20)
    asked_by = []

    def found(db, *args):
        asked_by.append(db.info.get(db_scope.SYSTEM))
        return theirs

    monkeypatch.setattr(employees.repository, "get_employee_by_email", found)
    monkeypatch.setattr(employees.repository, "get_employee_by_username", found)
    for check in (employees._email_in_use, employees._username_in_use):
        assert check("x") is True
        assert check("x", except_id=9) is False  # it's their own

    monkeypatch.setattr(imports.repository, "employees_by_emails", lambda db, v: {"a@x.co": found(db)})
    monkeypatch.setattr(imports.repository, "employees_by_usernames", lambda db, v: {"a": found(db)})
    assert imports._used_elsewhere(10, ["a@x.co", "b@x.co"], ["a", "b"]) == ({"a@x.co"}, {"a"})
    assert imports._used_elsewhere(20, ["a@x.co"], ["a"]) == (set(), set())
    assert asked_by == [True] * 8


def test_a_domain_another_organisation_has_is_taken(client, db, monkeypatch):
    from modules.custom_domains import service as domains

    asked_by = []

    def found(db, hostname):
        asked_by.append(db.info.get(db_scope.SYSTEM))
        return SimpleNamespace(id=1, organisation_id=20, hostname=hostname)

    monkeypatch.setattr(domains.provider, "enabled", lambda: True)
    monkeypatch.setattr(domains.repository, "get_by_hostname", found)
    res = client.post("/custom-domains", json={"hostname": "forms.other.com"}, headers=employee_token(is_admin=True))
    assert res.status_code == 409 and _code(res) == "custom_domains.taken"
    assert asked_by == [True]


# --- tests can't reach a real database ------------------------------------------------


@pytest.mark.parametrize("engine", [database.engine, database.system_engine], ids=["app", "system"])
def test_a_test_that_connects_for_real_fails(engine):
    with pytest.raises(AssertionError, match="real database"):
        engine.connect()
    assert len(conftest._real_connections) == 1
    conftest._real_connections.clear()  # or this test would fail as well
