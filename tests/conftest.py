"""Test harness that never touches a real database.

Requests go through the real app (middleware, auth, routing, error handlers)
with real signed tokens. `get_db` yields a FakeSession that records writes,
and each test stubs the repository functions it relies on. TestClient is
used without a `with` block, so the app's startup DB ping never runs.

Code that looks across organisations opens `db.system_session()` itself, past
the `get_db` override: it gets the same FakeSession, marked as a system one.
A test that still reaches a real engine fails (see _no_real_database).
"""

import os

# tests never touch the real Redis; counts stay in this process
os.environ["RATE_LIMIT_BACKEND"] = "memory"

import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

import db as database
import main
from common import db_scope
from common.rate_limit import limiter
from db import get_db
from modules.auth.service import _encode_access_token
from modules.forms.model import Form, FormField, FormVersion
from modules.submissions.model import Submission


class FakeSession:
    def __init__(self):
        self.added = []
        self.deleted = []
        self.commits = 0
        self.rollbacks = 0
        self.info = {}  # where db_scope keeps the session's organisation
        self._next_id = 1000

    def _assign_id(self, obj):
        if getattr(obj, "id", None) is None:
            obj.id = self._next_id
            self._next_id += 1

    def add(self, obj):
        self.added.append(obj)

    def flush(self):
        for obj in self.added:
            self._assign_id(obj)

    def commit(self):
        self.flush()
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def begin_nested(self):
        # a savepoint: nothing to undo in memory, so just run the block
        from contextlib import nullcontext

        return nullcontext()

    def refresh(self, obj):
        self._assign_id(obj)
        # rows added to a relationship get their ids at flush, like children
        for child in getattr(obj, "fields", None) or []:
            self._assign_id(child)

    def delete(self, obj):
        self.deleted.append(obj)

    def close(self):
        pass

    def execute(self, *_args, **_kwargs):
        raise AssertionError("unexpected query: stub the repository function instead")


class FakeSystemSession:
    """The test's FakeSession as `system_session()` opens it: writes land in
    the same place, but it's marked as one that sees every organisation."""

    def __init__(self, db):
        self._db = db
        self.info = {db_scope.SYSTEM: True}

    def __getattr__(self, name):
        return getattr(self._db, name)


@pytest.fixture
def db():
    return FakeSession()


@pytest.fixture
def client(db):
    def session_of_a_request():
        # the app opens a new session per request; here one is shared, so
        # it forgets the organisation the last request worked for
        db.info.clear()
        return db

    main.app.dependency_overrides[get_db] = session_of_a_request
    yield TestClient(main.app)
    main.app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _system_sessions_are_fake(monkeypatch, db):
    monkeypatch.setattr(database, "SystemSession", lambda: FakeSystemSession(db))


_real_connections: list[str] = []


def _refuse_to_connect(dialect, record, args, params):
    _real_connections.append(str(params.get("host")))
    raise AssertionError("a test tried to connect to a real database: stub what it reads instead")


for _engine in (database.engine, database.system_engine):
    event.listen(_engine, "do_connect", _refuse_to_connect)


@pytest.fixture(autouse=True)
def _no_real_database():
    # checked again at the end, as code under test may swallow the error
    yield
    tried = len(_real_connections)
    _real_connections.clear()
    assert not tried, "the test tried to connect to a real database"


from modules.auth import service as _auth_service  # noqa: E402

REAL_VERIFY_SESSION = _auth_service.verify_session


@pytest.fixture(autouse=True)
def _sessions_are_open(monkeypatch):
    # every access token is checked against its employee's row (M1); tests
    # sign tokens for employees the fake session doesn't have. Tests of that
    # check put the real one back (REAL_VERIFY_SESSION).
    monkeypatch.setattr(_auth_service, "verify_session", lambda db, payload: None)


@pytest.fixture(autouse=True)
def _no_embedding_model(monkeypatch):
    # real text grading loads (and first downloads) an embedding model
    from common.services.text_scoring.scorer import Comparison
    from modules.submissions import text_grading

    monkeypatch.setattr(text_grading, "compare", lambda answer, reference: Comparison(0.5))


@pytest.fixture(autouse=True)
def _no_customer_assignments(monkeypatch):
    # finished public responses look up the customer's assignment (T2.5.7)
    from modules.customer_assignments import repository as assignments_repo

    monkeypatch.setattr(assignments_repo, "find", lambda db, **kw: None)


from modules.workflow_tasks import repository as _tasks_repository  # noqa: E402

REAL_HAS_APPROVAL = _tasks_repository.has_approval

from modules.organisations import service as _organisations_service  # noqa: E402

REAL_BRAND_FOR = _organisations_service.brand_for

from modules.custom_domains import service as _custom_domains_service  # noqa: E402

REAL_PUBLIC_ORIGIN = _custom_domains_service.public_origin


@pytest.fixture(autouse=True)
def _links_know_their_organisation(monkeypatch):
    # a public link, or a tablet's code or token, is first looked up for its
    # organisation only; tests stub the full lookup, so the answer is its row's
    from modules.forms import repository as forms_repo
    from modules.kiosks import repository as kiosks_repo

    def organisation_of(row):
        return row.organisation_id if row is not None else None

    monkeypatch.setattr(forms_repo, "organisation_of_token",
                        lambda db, token: organisation_of(forms_repo.get_form_by_token(db, token)))
    monkeypatch.setattr(kiosks_repo, "organisation_of_token_hash",
                        lambda db, hashed: organisation_of(kiosks_repo.get_by_token_hash(db, hashed)))
    monkeypatch.setattr(kiosks_repo, "organisation_of_code_hash",
                        lambda db, hashed: organisation_of(kiosks_repo.get_by_code_hash(db, hashed)))


@pytest.fixture(autouse=True)
def _no_brand(monkeypatch):
    # respondent pages carry the organisation's brand (T2.10.16), read from
    # its row; tests of it put the real one back (REAL_BRAND_FOR)
    from modules.organisations import service as organisations_service

    monkeypatch.setattr(organisations_service, "brand_for", lambda db, organisation_id: None)


@pytest.fixture(autouse=True)
def _no_custom_domain(monkeypatch):
    # emailed links go on the organisation's verified domain (T2.10.17), and a
    # request from another origin asks whose it is; none unless a test sets one
    from modules.custom_domains import repository as custom_domains_repo

    monkeypatch.setattr(_custom_domains_service, "public_origin", lambda db, organisation_id: None)
    monkeypatch.setattr(custom_domains_repo, "verified_hosts", lambda db: {})


@pytest.fixture(autouse=True)
def _nobody_approves(monkeypatch):
    # an edit asks whether a workflow has the response approved (E3.5);
    # tests of that put the real query back (REAL_HAS_APPROVAL)
    monkeypatch.setattr(_tasks_repository, "has_approval", lambda db, submission_id, organisation_id: False)


from modules.submissions import service as _submissions_service  # noqa: E402

REAL_WORKFLOW_DECISIONS = _submissions_service.workflow_decisions


@pytest.fixture(autouse=True)
def _no_workflow_decides(monkeypatch):
    # reading a finished response asks what its workflows made of it; tests of
    # that put the real one back (REAL_WORKFLOW_DECISIONS)
    monkeypatch.setattr(_submissions_service, "workflow_decisions", lambda db, submissions: {})


@pytest.fixture(autouse=True)
def _no_locks(monkeypatch):
    # requests that change a response (or a form's draft) lock it first; the
    # fake session has no rows
    from modules.forms import repository as forms_repo
    from modules.submissions import repository as submissions_repo

    monkeypatch.setattr(forms_repo, "lock_form", lambda db, form_id: None)

    monkeypatch.setattr(submissions_repo, "lock_submission", lambda db, submission_id: None)
    monkeypatch.setattr(submissions_repo, "lock_respondent", lambda db, form_id, who: None)


@pytest.fixture(autouse=True)
def _no_heartbeat(monkeypatch):
    # a job that finishes is written down in Redis, and the tick reads it
    # (T3.7.6); tests of that put a fake one here
    from common.worker import heartbeat

    monkeypatch.setattr(heartbeat, "get_redis", lambda: None)


@pytest.fixture(autouse=True)
def _no_kept_answers(monkeypatch):
    # charts' answers in Redis (T4.7.6); tests of that put a fake one there
    from modules.dashboards import cache

    monkeypatch.setattr(cache, "get_redis", lambda: None)


@pytest.fixture(autouse=True)
def _fresh_rate_limits():
    limiter.reset()
    yield
    limiter.reset()


def employee_token(
    id=1,
    organisation_id=10,
    permissions=(),
    is_admin=False,
    is_platform_admin=False,
    assigned_unit_ids=(),
    unit_id=None,
    role_id=None,
) -> dict[str, str]:
    token = _encode_access_token(
        {
            "principal": "employee",
            "id": id,
            "sub": f"employee:{id}",
            "jti": uuid.uuid4().hex,
            "organisation_id": organisation_id,
            "is_admin": is_admin,
            "is_platform_admin": is_platform_admin,
            "permissions": list(permissions),
            "unit_id": unit_id,
            "role_id": role_id,
            "assigned_unit_ids": list(assigned_unit_ids),
        }
    )
    return {"Authorization": f"Bearer {token}"}


def customer_token(id=50) -> dict[str, str]:
    token = _encode_access_token(
        {"principal": "customer", "id": id, "sub": f"customer:{id}", "jti": uuid.uuid4().hex}
    )
    return {"Authorization": f"Bearer {token}"}


def make_form(published: bool = True, **overrides) -> Form:
    """An exam in org 10 created by employee 1, with sections, graded
    questions and a correct answer on each, published as version 1 (as an
    active form always is)."""
    data = dict(
        id=7,
        name="Safety exam",
        description="Read carefully",
        type="exam",
        is_active=True,
        is_archived=False,
        submitter_type=["employee", "customer"],
        assigned_to_units=None,
        time_limit_minutes=30,
        max_attempts=1,
        results_revealed=False,
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        created_by=1,
        organisation_id=10,
        public_token="tok",
        sections=[
            {"id": 1, "title": "Basics", "description": None, "order": 0, "score_weight": 1.0},
            {"id": 2, "title": "More", "description": None, "order": 1, "score_weight": 3.0},
        ],
    )
    data.update(overrides)
    form = Form(**data)
    form.fields = [
        FormField(
            id=101, key="k101", question="Pick A", type="single_choice", options=["A", "B"],
            right_answer="A", order=0, help_text=None, is_required=True,
            score_weight=1.0, section_id=1, branching=None,
        ),
        FormField(
            id=102, key="k102", question="Explain", type="text", options=None,
            right_answer="Because of physics", order=1, help_text=None,
            is_required=False, score_weight=1.0, section_id=2, branching=None,
        ),
    ]
    if published:
        republish(form)
    return form


def republish(form: Form) -> FormVersion:
    """Publishes the form's draft as its next version, as /publish would."""
    from modules.forms.service import snapshot_of

    number = form.current_version.number + 1 if form.current_version is not None else 1
    version = FormVersion(
        id=form.id * 100 + number, form_id=form.id, number=number, snapshot=snapshot_of(form),
        published_at=datetime(2026, 1, 1, tzinfo=timezone.utc), published_by=form.created_by,
    )
    form.current_version = version
    form.current_version_id = version.id
    return version


def make_submission(form: Form, **overrides) -> Submission:
    data = dict(
        id=500, form_id=form.id, status="in_progress", answers={}, user_id=2,
        customer_id=None, attempt_number=1, results_revealed=False, score=None,
        started_at=datetime(2026, 1, 1, tzinfo=timezone.utc), expires_at=None,
        submitted_at=None,
    )
    data.update(overrides)
    submission = Submission(**data)
    submission.form = form
    if "form_version" not in overrides:
        submission.form_version = form.current_version
        submission.form_version_id = form.current_version_id
    return submission


from modules.subscriptions import repository as _subscriptions_repository  # noqa: E402


@pytest.fixture(autouse=True)
def _subscriptions_never_end(monkeypatch):
    # public pages, the session and background jobs look up the organisation's
    # subscription end; tests that care (test_subscription.py) set their own
    monkeypatch.setattr(_subscriptions_repository, "subscription_end_of", lambda db, organisation_id: None)


from modules.notifications import repository as _notifications_repository  # noqa: E402


@pytest.fixture(autouse=True)
def _no_ended_subscriptions_to_skip(monkeypatch):
    monkeypatch.setattr(_notifications_repository, "skip_due_of_ended_subscriptions", lambda db, today: 0)
