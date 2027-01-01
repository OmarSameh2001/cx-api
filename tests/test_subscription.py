"""Subscriptions: plans, the end date and what an ended subscription does.

subscription_end is the last day, inclusive, in UTC; None never ends. From the
next day the organisation's staff can read and export but every write is 403
`organisations.subscription_expired`; platform admins are never blocked; the
public pages close; background sends are skipped."""

from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from common.errors import AppError
from modules.auth import repository as auth_repo
from modules.auth import service as auth_service
from modules.organisations import repository as orgs_repo
from modules.organisations.model import Organisation
from modules.subscriptions import policy, repository as sub_repo, service as sub_service
from modules.subscriptions.model import SubscriptionPlan
from tests.conftest import REAL_VERIFY_SESSION, employee_token

from modules.notifications import repository as _notifications_repository  # noqa: E402

# conftest stubs it for other tests; this is the real one
REAL_SKIP_DELIVERIES = _notifications_repository.skip_due_of_ended_subscriptions

TODAY = policy.today()
YESTERDAY = TODAY - timedelta(days=1)
TOMORROW = TODAY + timedelta(days=1)


# --- the rule -------------------------------------------------------------------------


def test_no_end_never_expires():
    assert policy.is_expired(None) is False
    s = policy.status_of(None)
    assert (s.end, s.expired, s.days_left) == (None, False, None)


def test_the_last_day_is_inclusive():
    on = date(2026, 12, 31)
    assert policy.is_expired(on, on=on) is False
    assert policy.is_expired(on, on=on + timedelta(days=1)) is True
    assert policy.is_expired(on, on=on - timedelta(days=1)) is False


def test_status_counts_days_down_to_the_last_day():
    on = date(2026, 12, 1)
    assert policy.status_of(date(2026, 12, 15), on=on).days_left == 14
    assert policy.status_of(on, on=on).days_left == 0
    s = policy.status_of(date(2026, 11, 30), on=on)
    assert (s.expired, s.days_left) == (True, -1)


@pytest.mark.parametrize("method,path", [
    ("GET", "/forms"), ("GET", "/results/overview"), ("HEAD", "/forms"),
    ("POST", "/auth/refresh"), ("POST", "/auth/logout"), ("PUT", "/auth/me/preferences"),
    ("POST", "/auth/sso/google/link"), ("POST", "/passwords/forgot"), ("POST", "/passwords/reset"),
    ("POST", "/results/summary"), ("POST", "/results/export"), ("POST", "/results/query"),
    ("POST", "/results/overview"), ("POST", "/forms/7/dry-run"), ("POST", "/workflows/7/check"), ("POST", "/workflows/7/simulate"),
    ("POST", "/notifications/read-all"), ("POST", "/notifications/5/read"), ("POST", "/notifications/5/unread"),
])
def test_what_an_expired_organisation_can_still_do(method, path):
    assert policy.is_read_only_request(method, path)


@pytest.mark.parametrize("method,path", [
    ("POST", "/forms"), ("PATCH", "/forms/7"), ("DELETE", "/forms/7"), ("POST", "/forms/7/publish"),
    ("POST", "/units"), ("POST", "/employees"), ("PUT", "/roles/3/permissions"),
    ("POST", "/submissions/start"), ("PUT", "/submissions/4/grading"), ("PATCH", "/organisations/10"),
    ("POST", "/files/uploads"), ("PUT", "/slack"), ("POST", "/notifications/test"),
    ("POST", "/ai/forms/generate"), ("POST", "/forms/7/prefill-links"), ("POST", "/customers/import"),
    # lookalikes of the open paths
    ("POST", "/authors"), ("POST", "/results/summary/extra"), ("POST", "/notifications/5/delete"),
    ("POST", "/workflows/7/publish"), ("POST", "/workflows/7/versions/check"), ("POST", "/forms/7/check"),
])
def test_everything_else_is_a_write(method, path):
    assert not policy.is_read_only_request(method, path)


def test_platform_admins_are_never_blocked():
    policy.ensure_writable(YESTERDAY, method="POST", path="/forms", is_platform_admin=True)


def test_ensure_writable_names_the_end_date():
    with pytest.raises(AppError) as e:
        policy.ensure_writable(YESTERDAY, method="POST", path="/forms", is_platform_admin=False)
    assert e.value.status_code == 403 and e.value.code == "organisations.subscription_expired"
    assert YESTERDAY.isoformat() in str(e.value.params.values())


# --- every authenticated request ------------------------------------------------------------


@pytest.fixture
def ends(monkeypatch):
    """The organisation's end date, as the session check reads it."""
    holder = {"end": None}
    monkeypatch.setattr(auth_service, "verify_session", lambda db, payload: holder["end"])
    return holder


def admin(**kw):
    return employee_token(organisation_id=10, is_admin=True, permissions=["forms:update", "forms:read"], **kw)


@pytest.fixture
def org(monkeypatch):
    org = Organisation(id=10, name="Acme", subscription_end=None, subscription_plan_id=None)
    monkeypatch.setattr(orgs_repo, "get_organisation", lambda db, oid: org if oid == 10 else None)
    return org


def test_staff_of_an_expired_organisation_cannot_write(client, ends, org):
    ends["end"] = YESTERDAY
    res = client.patch("/organisations/10", json={"name": "x"}, headers=admin())
    assert res.status_code == 403
    assert res.json()["error"] == "organisations.subscription_expired"
    assert org.name == "Acme"


def test_the_refusal_comes_in_the_callers_language(client, ends, org):
    ends["end"] = YESTERDAY
    res = client.patch("/organisations/10", json={"name": "x"}, headers={**admin(), "Accept-Language": "ar"})
    assert res.status_code == 403 and "اشتراك" in res.json()["detail"]


def test_they_still_read(client, ends, org):
    ends["end"] = YESTERDAY
    assert client.get("/organisations/10", headers=admin()).status_code == 200
    assert client.get("/auth/me", headers=admin()).status_code == 200


def test_the_last_day_still_writes(client, ends, org):
    ends["end"] = TODAY
    assert client.patch("/organisations/10", json={"name": "x"}, headers=admin()).status_code == 200


def test_a_platform_admin_in_an_expired_organisation_still_writes(client, ends, org):
    ends["end"] = YESTERDAY
    headers = employee_token(organisation_id=10, is_platform_admin=True)
    assert client.patch("/organisations/10", json={"name": "x"}, headers=headers).status_code == 200


def test_session_endpoints_stay_open(client, ends, org, monkeypatch):
    monkeypatch.setattr(auth_service, "set_preferred_locale", lambda db, employee_id, locale: locale)
    ends["end"] = YESTERDAY
    res = client.put("/auth/me/preferences", json={"locale": "en"}, headers=admin())
    assert res.status_code == 200


def test_the_end_date_comes_from_the_one_session_query(monkeypatch):
    # verify_session returns the date session_state already read: no query of its own
    monkeypatch.setattr(auth_service, "verify_session", REAL_VERIFY_SESSION)
    state = dict(is_active=True, organisation_id=10, role_id=None, unit_id=None, is_platform_admin=False,
                 session_open=True, is_admin=False, permissions=[], subscription_end=YESTERDAY)
    calls = []
    monkeypatch.setattr(auth_repo, "session_state", lambda db, eid, jti: calls.append(1) or state)
    payload = dict(id=1, jti="j", organisation_id=10, role_id=None, unit_id=None, is_platform_admin=False)
    assert REAL_VERIFY_SESSION(object(), payload) == YESTERDAY
    state["subscription_end"] = None
    assert REAL_VERIFY_SESSION(object(), payload) is None
    assert len(calls) == 2


def test_the_session_query_selects_the_organisations_end():
    sql = str(auth_repo.session_statement(1, "abc").compile(dialect=postgresql.dialect()))
    assert "organisations.subscription_end" in sql and "JOIN organisations" in sql


def test_the_session_still_ends_when_the_old_checks_fail(monkeypatch):
    state = dict(is_active=False, organisation_id=10, role_id=None, unit_id=None, is_platform_admin=False,
                 session_open=True, is_admin=False, permissions=[], subscription_end=YESTERDAY)
    monkeypatch.setattr(auth_repo, "session_state", lambda db, eid, jti: state)
    with pytest.raises(auth_service.AuthError):
        REAL_VERIFY_SESSION(object(), dict(id=1, jti="j"))


# --- the organisation's own screens ------------------------------------------------------------


def test_the_organisation_read_carries_its_status(client, ends, org):
    org.subscription_end = YESTERDAY
    body = client.get("/organisations/10", headers=admin()).json()
    assert body["subscription"]["expired"] is True and body["subscription"]["days_left"] == -1
    assert body["subscription_end"] == YESTERDAY.isoformat()


def test_the_list_carries_it_too(client, ends, org, monkeypatch):
    org.subscription_end = TOMORROW
    body = client.get("/organisations", headers=admin()).json()
    assert body["items"][0]["subscription"] == {"end": TOMORROW.isoformat(), "expired": False, "days_left": 1}


def test_platform_admin_sets_and_clears_the_end_and_plan(client, ends, org, db, monkeypatch):
    monkeypatch.setattr(sub_repo, "get_plan", lambda db, pid: SubscriptionPlan(id=pid, name="Gold"))
    headers = employee_token(organisation_id=10, is_platform_admin=True)
    res = client.patch("/organisations/10", json={"subscription_end": "2027-03-01", "subscription_plan_id": 3},
                       headers=headers)
    assert res.status_code == 200 and org.subscription_end == date(2027, 3, 1) and org.subscription_plan_id == 3
    res = client.patch("/organisations/10", json={"subscription_end": None, "subscription_plan_id": None},
                       headers=headers)
    assert res.status_code == 200 and org.subscription_end is None and org.subscription_plan_id is None


def test_an_unknown_plan_is_404_not_a_server_error(client, ends, org, monkeypatch):
    monkeypatch.setattr(sub_repo, "get_plan", lambda db, pid: None)
    headers = employee_token(organisation_id=10, is_platform_admin=True)
    res = client.patch("/organisations/10", json={"subscription_plan_id": 99}, headers=headers)
    assert res.status_code == 404 and res.json()["error"] == "subscriptions.not_found"


def test_a_null_name_cannot_blank_the_organisation(client, ends, org):
    headers = employee_token(organisation_id=10, is_platform_admin=True)
    assert client.patch("/organisations/10", json={"name": None, "industry": "x"}, headers=headers).status_code == 200
    assert org.name == "Acme"


def test_the_platforms_change_is_audited(client, ends, org, db, monkeypatch):
    recorded = []
    from modules.audit import service as audit

    monkeypatch.setattr(audit, "record", lambda db, action, **kw: recorded.append((action, kw.get("changes"))))
    headers = employee_token(organisation_id=10, is_platform_admin=True)
    client.patch("/organisations/10", json={"subscription_end": "2027-03-01"}, headers=headers)
    assert recorded and recorded[0][0] == "organisation.updated"
    assert "subscription_end" in recorded[0][1]


def test_renewing_is_a_warning_in_the_audit_log():
    from modules.audit.catalogue import TRACKED, Severity

    assert TRACKED["Organisation"].escalate["subscription_end"] >= Severity.WARNING


# --- isolation ------------------------------------------------------------------------------------


def test_an_organisation_admin_cannot_change_their_own_subscription(client, ends, org, db):
    org.subscription_end, org.subscription_plan_id = TOMORROW, 1
    for change in ({"subscription_end": "2099-01-01"}, {"subscription_end": None}, {"subscription_plan_id": 2},
                   {"subscription_plan_id": None}):
        res = client.patch("/organisations/10", json=change, headers=admin())
        assert res.status_code == 403, change
    assert org.subscription_end == TOMORROW and db.commits == 0


def test_another_organisation_is_not_found(client, ends, org):
    assert client.get("/organisations/20", headers=admin()).status_code == 404
    assert client.patch("/organisations/20", json={"name": "x"}, headers=admin()).status_code == 404


@pytest.mark.parametrize("who", [admin, lambda: employee_token(organisation_id=10)])
def test_the_plan_catalogue_is_platform_only(client, ends, who):
    h = who()
    assert client.get("/subscription-plans", headers=h).status_code == 403
    assert client.get("/subscription-plans/1", headers=h).status_code == 403
    assert client.post("/subscription-plans", json={"name": "x"}, headers=h).status_code == 403
    assert client.patch("/subscription-plans/1", json={"name": "x"}, headers=h).status_code == 403
    assert client.delete("/subscription-plans/1", headers=h).status_code == 403


def test_the_plan_catalogue_needs_a_login(client):
    assert client.get("/subscription-plans").status_code == 401


# --- plans -------------------------------------------------------------------------------------------


@pytest.fixture
def plans(monkeypatch):
    store = {1: SubscriptionPlan(id=1, name="Gold", benefits="All")}
    monkeypatch.setattr(sub_repo, "get_plan", lambda db, pid: store.get(pid))
    monkeypatch.setattr(sub_repo, "get_plan_by_name",
                        lambda db, name: next((p for p in store.values() if p.name.lower() == name.lower()), None))
    monkeypatch.setattr(sub_repo, "list_plans", lambda db: list(store.values()))
    monkeypatch.setattr(sub_repo, "count_organisations", lambda db, pid: 2 if pid == 1 else 0)

    def create(db, *, name, benefits):
        plan = SubscriptionPlan(id=len(store) + 1, name=name, benefits=benefits)
        store[plan.id] = plan
        return plan

    monkeypatch.setattr(sub_repo, "create_plan", create)
    monkeypatch.setattr(sub_repo, "update_plan", lambda db, plan, data: [setattr(plan, k, v) for k, v in data.items()])
    monkeypatch.setattr(sub_repo, "delete_plan", lambda db, plan: store.pop(plan.id))
    return store


def platform():
    return employee_token(organisation_id=10, is_platform_admin=True)


def test_platform_lists_and_creates_plans(client, ends, plans):
    assert client.get("/subscription-plans", headers=platform()).json()[0]["organisations"] == 2
    res = client.post("/subscription-plans", json={"name": "  Silver ", "benefits": "Some"}, headers=platform())
    assert res.status_code == 201 and res.json()["name"] == "Silver"


def test_a_duplicate_or_blank_name_is_refused(client, ends, plans):
    assert client.post("/subscription-plans", json={"name": "gold"}, headers=platform()).status_code == 409
    assert client.post("/subscription-plans", json={"name": "   "}, headers=platform()).status_code == 422


def test_a_plan_in_use_cannot_be_deleted(client, ends, plans):
    res = client.delete("/subscription-plans/1", headers=platform())
    assert res.status_code == 409 and res.json()["error"] == "subscriptions.in_use"


def test_a_missing_plan_is_404(client, ends, plans):
    assert client.get("/subscription-plans/9", headers=platform()).status_code == 404
    assert client.patch("/subscription-plans/9", json={"name": "x"}, headers=platform()).status_code == 404
    assert client.delete("/subscription-plans/9", headers=platform()).status_code == 404


def test_plan_changes_are_audited(client, ends, plans, monkeypatch):
    recorded = []
    from modules.audit import service as audit

    monkeypatch.setattr(audit, "record", lambda db, action, **kw: recorded.append(action))
    client.post("/subscription-plans", json={"name": "Silver"}, headers=platform())
    client.patch("/subscription-plans/1", json={"benefits": "More"}, headers=platform())
    assert recorded == ["subscription_plan.created", "subscription_plan.updated"]


# --- public links, customer links and kiosks -----------------------------------------------------------


def _public_form(monkeypatch):
    from modules.custom_domains import service as custom_domains
    from modules.forms import repository as forms_repository

    form = SimpleNamespace(is_archived=False, is_active=True, type="questionnaire", submitter_type=["customer"],
                           organisation_id=10)
    monkeypatch.setattr(forms_repository, "get_form_by_token", lambda db, token: form)
    monkeypatch.setattr(custom_domains, "ensure_form_on_its_domain", lambda db, origin, org_id: None)
    return form


def test_an_ended_subscription_closes_the_public_link(db, monkeypatch):
    from modules.public_api import service as public

    _public_form(monkeypatch)
    monkeypatch.setattr(sub_repo, "subscription_end_of", lambda db, org_id: YESTERDAY)
    with pytest.raises(AppError) as e:
        public._get_form_for_public(db, "tok")
    # the same message as any closed form: nothing about billing
    assert e.value.status_code == 409 and e.value.code == "public_forms.closed"


def test_an_active_subscription_leaves_the_public_link_alone(db, monkeypatch):
    from modules.public_api import service as public

    _public_form(monkeypatch)
    monkeypatch.setattr(public, "published", lambda form: "the view")
    for end in (None, TODAY, TOMORROW):
        monkeypatch.setattr(sub_repo, "subscription_end_of", lambda db, org_id, end=end: end)
        assert public._get_form_for_public(db, "tok") == "the view"


def test_organisation_is_active(db, monkeypatch):
    monkeypatch.setattr(sub_repo, "subscription_end_of", lambda db, org_id: YESTERDAY)
    assert sub_service.organisation_is_active(db, 10) is False
    assert sub_service.organisation_is_active(db, None) is True


# --- background work ---------------------------------------------------------------------------------------


class Spy:
    def __init__(self):
        self.statements = []

    def execute(self, stmt, *a, **k):
        self.statements.append(stmt)
        return SimpleNamespace(rowcount=3)


def test_pending_deliveries_of_ended_subscriptions_are_skipped():
    spy = Spy()
    assert REAL_SKIP_DELIVERIES(spy, today=TODAY) == 3
    sql = str(spy.statements[0].compile(dialect=postgresql.dialect()))
    assert "UPDATE notification_deliveries" in sql and "organisations.subscription_end <" in sql
    assert "notification_deliveries.status =" in sql


def test_connector_claims_leave_out_ended_organisations(monkeypatch):
    from modules.connectors import repository

    captured = []

    class Rows:
        def __iter__(self):
            return iter([])

    class FakeDb:
        def scalars(self, stmt):
            captured.append(stmt)
            return Rows()

    repository.claim_due(FakeDb(), now=TODAY, limit=5, hold=timedelta(seconds=5), today=TODAY)
    sql = str(captured[0].compile(dialect=postgresql.dialect()))
    assert "organisations.subscription_end <" in sql and "NOT IN" in sql
    captured.clear()
    repository.claim_due(FakeDb(), now=TODAY, limit=5, hold=timedelta(seconds=5))
    assert "subscription_end" not in str(captured[0].compile(dialect=postgresql.dialect()))
