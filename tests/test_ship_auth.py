"""Ship review, authentication and sessions.

Every defect found in the review is fixed, so these all run as normal tests.
"""

import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest

from common.rate_limit import limiter
from config import AuthEnv, SSOEnv
from modules.auth import repository as auth_repo
from modules.auth import service as auth_service
from modules.audit import repository as audit_repo
from tests.conftest import REAL_VERIFY_SESSION, employee_token

API_DIR = Path(__file__).resolve().parent.parent


def _claims(**over):
    now = int(time.time())
    base = {
        "principal": "employee", "id": 1, "sub": "employee:1", "jti": uuid.uuid4().hex,
        "organisation_id": 10, "is_admin": False, "is_platform_admin": False,
        "permissions": [], "unit_id": None, "role_id": None, "assigned_unit_ids": [],
        "iss": AuthEnv.JWT_ISSUER, "iat": now, "exp": now + 600, "typ": "access",
    }
    return {**base, **over}


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _sign(claims, secret=None, alg="HS256", drop=()):
    claims = {k: v for k, v in claims.items() if k not in drop}
    return jwt.encode(claims, secret or AuthEnv.JWT_SECRET, algorithm=alg)


# --- token verification: correct behaviour ---------------------------------------------------


def test_a_valid_token_is_accepted(client):
    assert client.get("/auth/me", headers=_bearer(_sign(_claims()))).status_code == 200


@pytest.mark.parametrize(
    "token",
    [
        _sign(_claims(), secret="some-other-secret"),
        _sign(_claims(exp=int(time.time()) - 5)),
        _sign(_claims(iss="someone-else")),
        _sign(_claims(typ="refresh")),
        _sign(_claims(principal="customer")),
        "not-a-jwt",
        "",
    ],
    ids=["wrong-secret", "expired", "wrong-issuer", "refresh-typed", "customer", "garbage", "empty"],
)
def test_bad_access_tokens_are_refused(client, token):
    assert client.get("/auth/me", headers=_bearer(token)).status_code == 401


def test_alg_none_is_refused(client):
    import base64
    import json

    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    token = f"{b({'alg': 'none', 'typ': 'JWT'})}.{b(_claims())}."
    assert client.get("/auth/me", headers=_bearer(token)).status_code == 401


def test_a_real_refresh_token_cannot_be_used_as_an_access_token(client):
    token, _jti = auth_service._encode_refresh_token("employee", 1, None, None)
    assert client.get("/auth/me", headers=_bearer(token)).status_code == 401


def test_an_access_token_cannot_be_used_to_refresh(client, monkeypatch):
    token = employee_token()["Authorization"].split(" ")[1]
    client.cookies.set(AuthEnv.REFRESH_COOKIE_NAME, token)
    assert client.post("/auth/refresh").status_code == 401


def test_the_refresh_secret_differs_from_the_access_secret():
    assert AuthEnv.JWT_REFRESH_SECRET != AuthEnv.JWT_SECRET


def test_access_token_lifetime_is_short():
    assert AuthEnv.ACCESS_TOKEN_EXPIRE_MINUTES <= 15


# --- SHIP: token verification defects ----------------------------------------------------------


def test_a_token_without_exp_is_refused(client):
    token = _sign(_claims(), drop=("exp",))
    assert client.get("/auth/me", headers=_bearer(token)).status_code == 401


def test_the_default_jwt_secret_is_refused_when_cookies_are_secure():
    """Production sets COOKIE_SECURE=true; booting there with the built-in
    secret (anyone can forge tokens for any organisation) must fail."""
    code = "import config.AuthEnv as a; print(a.JWT_SECRET)"
    env = {k: v for k, v in __import__("os").environ.items() if k != "JWT_SECRET"}
    env["COOKIE_SECURE"] = "true"
    out = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, r'{API_DIR}'); {code}"],
                         capture_output=True, text=True, env=env, cwd=str(API_DIR))
    assert out.returncode != 0, "booted in a secure deployment with the default JWT secret"


# --- SHIP: stale sessions -----------------------------------------------------------------------


def _employee(**over):
    base = dict(id=1, organisation_id=10, is_active=True, role_id=None, unit_id=None,
                is_platform_admin=False, refresh_tokens=[], preferred_locale=None)
    return SimpleNamespace(**{**base, **over})


def _state(**over):
    base = dict(is_active=True, organisation_id=10, role_id=None, unit_id=None, is_platform_admin=False,
                session_open=True, is_admin=False, permissions=[])
    return {**base, **over}


@pytest.fixture
def real_check(monkeypatch):
    """The per-request check of the token against the employee's row, with the
    row's state set by each test."""
    monkeypatch.setattr(auth_service, "verify_session", REAL_VERIFY_SESSION)
    holder = {"state": _state()}
    monkeypatch.setattr(auth_repo, "session_state", lambda db, eid, jti: holder["state"])
    return holder


def _me(client):
    return client.get("/auth/me", headers=employee_token(id=1, organisation_id=10)).status_code


def test_a_token_that_still_matches_its_employee_is_accepted(client, real_check):
    assert _me(client) == 200


def test_a_deactivated_employees_access_token_is_refused(client, real_check):
    real_check["state"] = _state(is_active=False)
    assert _me(client) == 401


def test_a_deleted_employees_access_token_is_refused(client, real_check):
    real_check["state"] = None
    assert _me(client) == 401


def test_the_access_token_dies_with_its_session(client, real_check):
    # logout, logout-all or being pushed out removed the session's jti
    real_check["state"] = _state(session_open=False)
    assert _me(client) == 401


@pytest.mark.parametrize("change", [
    dict(role_id=5), dict(unit_id=3), dict(is_platform_admin=True), dict(organisation_id=11),
])
def test_a_change_of_role_unit_or_organisation_ends_old_tokens(client, real_check, change):
    real_check["state"] = _state(**change)
    assert _me(client) == 401


def test_a_change_to_the_roles_permissions_ends_old_tokens(client, real_check, monkeypatch):
    perms = ["forms:read"]
    ps = auth_service.permission_signature(perms, False)
    token = auth_service._encode_access_token(_claims(ps=ps, role_id=None))
    real_check["state"] = _state(permissions=perms)
    assert client.get("/auth/me", headers=_bearer(token)).status_code == 200
    real_check["state"] = _state(permissions=["forms:read", "forms:delete"])
    assert client.get("/auth/me", headers=_bearer(token)).status_code == 401
    real_check["state"] = _state(permissions=[])
    assert client.get("/auth/me", headers=_bearer(token)).status_code == 401


def test_the_permission_signature_ignores_order_and_tracks_admin():
    sig = auth_service.permission_signature
    assert sig(["a:b", "c:d"], False) == sig(["c:d", "a:b"], False)
    assert sig(["a:b"], False) != sig(["a:b"], True)


def test_the_check_is_one_query_in_current_principal(client, monkeypatch):
    calls = []
    monkeypatch.setattr(auth_service, "verify_session", lambda db, payload: calls.append(payload["jti"]))
    assert _me(client) == 200 and len(calls) == 1


def test_issued_tokens_carry_the_permission_signature(db, sessions):
    access, _r, _ = _issue(db, sessions)
    assert auth_service.decode_access_token(access)["ps"] == auth_service.permission_signature([], False)


# --- refresh rotation ---------------------------------------------------------------------------


@pytest.fixture
def sessions(monkeypatch):
    emp = _employee(refresh_tokens=[])
    monkeypatch.setattr(auth_repo, "_principal", lambda db, t, i, lock=False: emp)
    monkeypatch.setattr(auth_repo, "get_employee_by_id", lambda db, eid: emp)
    monkeypatch.setattr(auth_repo, "get_role_claims", lambda db, rid: None)
    monkeypatch.setattr(auth_service, "get_descendant_unit_ids", lambda db, uid: [])
    return emp


def _issue(db, emp):
    return auth_service._issue_tokens(
        db, principal_type="employee", principal_id=emp.id,
        base_claims=auth_service._build_employee_claims(db, emp), user_agent=None, ip=None,
    )


def test_a_refresh_token_works_once_and_is_rotated(db, sessions):
    _a, refresh, _ = _issue(db, sessions)
    _a2, refresh2, _ = auth_service.refresh_session(db, refresh_token=refresh, user_agent=None, ip=None)
    assert refresh2 != refresh and len(sessions.refresh_tokens) == 1
    with pytest.raises(auth_service.AuthError):
        auth_service.refresh_session(db, refresh_token=refresh, user_agent=None, ip=None)


def test_refresh_of_an_inactive_account_is_refused(db, sessions):
    _a, refresh, _ = _issue(db, sessions)
    sessions.is_active = False
    with pytest.raises(auth_service.AuthError):
        auth_service.refresh_session(db, refresh_token=refresh, user_agent=None, ip=None)


def test_refresh_reads_the_roles_fresh(db, sessions, monkeypatch):
    _a, refresh, _ = _issue(db, sessions)
    sessions.role_id = 5
    monkeypatch.setattr(auth_repo, "get_role_claims", lambda db, rid: ("editor", False, ["forms:read"]))
    access, _r, _ = auth_service.refresh_session(db, refresh_token=refresh, user_agent=None, ip=None)
    assert auth_service.decode_access_token(access)["permissions"] == ["forms:read"]


def test_at_most_the_configured_number_of_sessions_are_kept(db, sessions):
    for _ in range(AuthEnv.MAX_REFRESH_TOKENS_PER_USER + 3):
        auth_repo.add_refresh_jti(db, "employee", 1, uuid.uuid4().hex)
    assert len(sessions.refresh_tokens) == AuthEnv.MAX_REFRESH_TOKENS_PER_USER


def test_reusing_a_rotated_refresh_token_ends_the_session(db, sessions):
    """Theft detection: the attacker's and the owner's copies diverge; when
    the old one is replayed, the newest one must stop working too."""
    _a, refresh, _ = _issue(db, sessions)
    _a2, newest, _ = auth_service.refresh_session(db, refresh_token=refresh, user_agent=None, ip=None)
    with pytest.raises(auth_service.AuthError):
        auth_service.refresh_session(db, refresh_token=refresh, user_agent=None, ip=None)  # replay
    assert sessions.refresh_tokens == []
    with pytest.raises(auth_service.AuthError):
        auth_service.refresh_session(db, refresh_token=newest, user_agent=None, ip=None)


def test_deactivating_an_employee_revokes_their_sessions():
    """Whatever code deactivates an employee (the auth repository listens on
    the column), their refresh tokens go, so reactivating revives nothing."""
    from modules.employees.model import Employee

    emp = Employee(is_active=True, refresh_tokens=["live-jti", "other"])
    emp.is_active = True
    assert emp.refresh_tokens == ["live-jti", "other"]
    emp.is_active = False
    assert emp.refresh_tokens == []
    emp.is_active = True
    assert emp.refresh_tokens == []


# --- sign-in -------------------------------------------------------------------------------------


@pytest.fixture
def login_world(monkeypatch):
    emp = _employee(email="ali@x.co", first_name="Ali", last_name="K", password=auth_service.hash_password("right-pass"), refresh_tokens=[])
    monkeypatch.setattr(auth_repo, "get_employee_by_email",
                        lambda db, email: emp if email.strip().lower() == "ali@x.co" else None)
    monkeypatch.setattr(auth_repo, "_principal", lambda db, t, i, lock=False: emp)
    monkeypatch.setattr(auth_repo, "get_role_claims", lambda db, rid: None)
    monkeypatch.setattr(auth_service, "get_descendant_unit_ids", lambda db, uid: [])
    monkeypatch.setattr(audit_repo, "count_failed_logins", lambda db, **kw: 0)
    # the audit log tracks only real model rows, not the stand-in employee
    monkeypatch.setattr(auth_service, "record_failed_login", lambda *a, **k: None)
    monkeypatch.setattr(auth_service.audit, "record", lambda *a, **k: None)
    return emp


def _login(client, email="ali@x.co", password="right-pass", ip="9.9.9.9"):
    return client.post("/auth/employee/login", json={"email": email, "password": password},
                       headers={"X-Forwarded-For": ip})


def test_login_sets_httponly_cookies_and_returns_no_token_in_the_body(client, login_world):
    res = _login(client)
    assert res.status_code == 200, res.text
    assert "access_token" not in res.text and "refresh_token" not in res.text
    cookies = res.headers.get_list("set-cookie")
    assert len(cookies) == 2
    for c in cookies:
        assert "HttpOnly" in c and "samesite=" in c.lower()
    refresh = next(c for c in cookies if c.startswith(AuthEnv.REFRESH_COOKIE_NAME))
    assert "Path=/auth" in refresh


def test_login_ignores_email_case_and_spaces(client, login_world):
    assert _login(client, email="ALI@X.CO").status_code == 200


def test_an_unknown_email_and_a_wrong_password_look_the_same(client, login_world):
    unknown = _login(client, email="nobody@x.co", password="x")
    wrong = _login(client, password="wrong")
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json() == wrong.json()


def test_a_disabled_account_is_only_revealed_with_the_right_password(client, login_world):
    login_world.is_active = False
    assert _login(client, password="wrong").status_code == 401
    assert _login(client).status_code == 403


def test_the_unknown_email_path_still_spends_a_password_check(monkeypatch, db):
    spent = []
    monkeypatch.setattr(auth_repo, "get_employee_by_email", lambda db, e: None)
    monkeypatch.setattr(auth_service, "_burn_password_check", lambda p: spent.append(p))
    monkeypatch.setattr(auth_service, "record_failed_login", lambda *a, **k: None)
    with pytest.raises(auth_service.AuthError):
        auth_service.login_employee(db, email="x@y.co", password="p", user_agent=None, ip=None)
    assert spent == ["p"]


def test_ten_wrong_passwords_from_one_ip_block_that_ip_for_that_account(client, login_world, monkeypatch):
    for _ in range(SSOEnv.LOGIN_FAILURES_PER_EMAIL):
        assert _login(client, password="bad", ip="8.8.8.8").status_code == 401
    assert _login(client, password="bad", ip="8.8.8.8").status_code == 429
    assert _login(client, password="right-pass", ip="8.8.8.8").status_code == 429


def test_an_attacker_cannot_lock_out_the_real_owner(client, login_world, monkeypatch):
    for i in range(SSOEnv.LOGIN_FAILURES_PER_EMAIL * 3):
        _login(client, password="bad", ip=f"8.8.{i}.1")
    assert _login(client, password="right-pass", ip="1.2.3.4").status_code == 200


def test_guessing_spread_over_many_ips_is_stopped_by_the_account_wide_limit(client, login_world, monkeypatch):
    monkeypatch.setattr(SSOEnv, "LOGIN_FAILURES_PER_EMAIL_ALL_IPS", 12)
    for i in range(12):
        assert _login(client, password="bad", ip=f"8.7.{i}.1").status_code == 401
    assert _login(client, password="bad", ip="8.7.99.1").status_code == 429


def test_the_email_failure_counter_ignores_case(client, login_world, monkeypatch):
    for i in range(SSOEnv.LOGIN_FAILURES_PER_EMAIL):
        _login(client, email="ALI@x.co" if i % 2 else "ali@X.co", password="bad", ip="8.8.9.9")
    assert _login(client, password="bad", ip="8.8.9.9").status_code == 429


def test_logout_without_a_cookie_still_clears_cookies(client):
    res = client.post("/auth/logout")
    assert res.status_code == 200 and res.json() == {"revoked": 0}


def test_x_forwarded_for_only_counts_trusted_proxy_entries(monkeypatch):
    from common.request_context import client_ip_from
    monkeypatch.setattr(AuthEnv, "TRUSTED_PROXY_COUNT", 1)
    assert client_ip_from("6.6.6.6, 1.2.3.4", "10.0.0.1") == "1.2.3.4"


# --- CORS and headers ----------------------------------------------------------------------------


def test_cors_allows_only_the_app_origins(client):
    ok = client.options("/auth/refresh", headers={"Origin": "http://localhost:3000",
                                                  "Access-Control-Request-Method": "POST"})
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:3000"
    for evil in ("https://evil.example", "https://cx-front-azure.vercel.app.evil.example", "null"):
        res = client.options("/auth/refresh", headers={"Origin": evil, "Access-Control-Request-Method": "POST"})
        assert "access-control-allow-origin" not in res.headers, evil


def test_responses_carry_nosniff(client):
    assert client.get("/").headers.get("x-content-type-options") == "nosniff"


def test_a_missing_token_is_a_401_not_a_500(client):
    for path in ("/auth/me", "/auth/session", "/employees", "/forms"):
        assert client.get(path).status_code == 401, path


def test_cookie_token_works_and_header_wins(client):
    good = _sign(_claims())
    client.cookies.set(AuthEnv.ACCESS_COOKIE_NAME, good)
    assert client.get("/auth/me").status_code == 200
    # a bad Authorization header is not rescued by a good cookie
    assert client.get("/auth/me", headers=_bearer("garbage")).status_code == 401


# --- redirects (SSO next) --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["//evil.example", "/\\evil.example", "https://evil.example", "javascript:alert(1)", "/\t/evil.example",
     "/login", "/sso/complete", "", None, "evil.example", "/a\nb"],
)
def test_safe_next_never_leaves_the_app(value):
    from modules.sso.service import safe_next
    assert safe_next(value) == "/"


def test_safe_next_keeps_app_paths():
    from modules.sso.service import safe_next
    assert safe_next("/forms/7?tab=results") == "/forms/7?tab=results"


# --- startup secrets, docs, CSRF, headers, limiter ------------------------------------------------


def _boot(**env):
    import os
    base = {k: v for k, v in os.environ.items() if k not in ("JWT_SECRET", "JWT_REFRESH_SECRET", "COOKIE_SECURE")}
    base.update(env)
    code = f"import sys; sys.path.insert(0, r'{API_DIR}'); import config.AuthEnv"
    return subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, env=base, cwd=str(API_DIR))


def test_production_refuses_a_short_jwt_secret():
    assert _boot(COOKIE_SECURE="true", JWT_SECRET="short").returncode != 0


def test_production_refuses_a_short_refresh_secret():
    assert _boot(COOKIE_SECURE="true", JWT_SECRET="x" * 40, JWT_REFRESH_SECRET="short").returncode != 0


def test_production_starts_with_proper_secrets():
    assert _boot(COOKIE_SECURE="true", JWT_SECRET="x" * 40, JWT_REFRESH_SECRET="y" * 40).returncode == 0


def test_dev_still_starts_with_the_default_secret_and_warns():
    out = _boot(COOKIE_SECURE="false")
    assert out.returncode == 0
    assert "INSECURE DEV SETTINGS" in out.stderr + out.stdout


def test_a_token_without_iat_is_refused(client):
    assert client.get("/auth/me", headers=_bearer(_sign(_claims(), drop=("iat",)))).status_code == 401


def test_security_headers_on_every_response(client):
    for res in (client.get("/"), client.get("/auth/me")):
        assert res.headers["x-content-type-options"] == "nosniff"
        assert res.headers["x-frame-options"] == "DENY"
        assert res.headers["referrer-policy"] == "no-referrer"


def test_hsts_only_when_cookies_are_secure(monkeypatch):
    from common.middleware import SecurityHeadersMiddleware
    assert not any(h[0] == b"strict-transport-security" for h in SecurityHeadersMiddleware(None).headers)
    monkeypatch.setattr(AuthEnv, "COOKIE_SECURE", True)
    assert any(h[0] == b"strict-transport-security" for h in SecurityHeadersMiddleware(None).headers)


def test_docs_are_on_in_dev(client):
    assert client.get("/openapi.json").status_code == 200


def test_docs_are_off_in_production():
    code = ("import sys; sys.path.insert(0, r'%s'); import main; "
            "print(main.app.openapi_url, main.app.docs_url)" % API_DIR)
    import os
    env = {**os.environ, "COOKIE_SECURE": "true", "JWT_SECRET": "x" * 40, "RATE_LIMIT_BACKEND": "memory"}
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, env=env, cwd=str(API_DIR))
    assert out.returncode == 0, out.stderr[-500:]
    assert out.stdout.strip().endswith("None None")


EVIL = {"Origin": "https://evil.example"}
APP = {"Origin": "http://localhost:3000"}


def test_a_cookie_request_from_another_site_is_refused(client):
    client.cookies.set(AuthEnv.ACCESS_COOKIE_NAME, _sign(_claims()))
    assert client.post("/auth/logout-all", headers=EVIL).status_code == 403
    assert client.post("/auth/logout-all", headers={"Referer": "https://evil.example/x"}).status_code == 403


def test_a_cookie_request_from_the_app_or_a_non_browser_passes(client, monkeypatch):
    monkeypatch.setattr(auth_repo, "get_employee_by_id", lambda db, i: None)
    monkeypatch.setattr(auth_repo, "clear_refresh_jtis", lambda *a: 0)
    client.cookies.set(AuthEnv.ACCESS_COOKIE_NAME, _sign(_claims()))
    assert client.post("/auth/logout-all", headers=APP).status_code == 200
    assert client.post("/auth/logout-all").status_code == 200  # no Origin: curl, a server
    assert client.post("/auth/logout-all", headers={"Referer": "http://localhost:3000/x"}).status_code == 200


def test_the_refresh_cookie_is_guarded_too(client):
    client.cookies.set(AuthEnv.REFRESH_COOKIE_NAME, "x")
    assert client.post("/auth/refresh", headers=EVIL).status_code == 403


def test_bearer_requests_and_reads_are_not_checked(client):
    assert client.get("/auth/me", headers={**EVIL, **_bearer(_sign(_claims()))}).status_code == 200
    client.cookies.set(AuthEnv.ACCESS_COOKIE_NAME, _sign(_claims()))
    assert client.get("/auth/me", headers=EVIL).status_code == 200


def test_public_internal_and_sso_paths_skip_the_origin_check(client):
    client.cookies.set(AuthEnv.ACCESS_COOKIE_NAME, _sign(_claims()))
    for path in ("/public/forms/nothing/submit", "/internal/jobs/tick"):
        assert client.post(path, headers=EVIL).status_code != 403, path
    assert client.post("/auth/sso/google/callback", headers=EVIL).status_code == 405  # not our 403


def test_full_rate_limiter_evicts_old_keys_not_everything():
    from common.rate_limit import SlidingWindowLimiter
    import common.rate_limit as rl

    lim = SlidingWindowLimiter()
    old = rl._MAX_KEYS
    rl._MAX_KEYS = 100
    try:
        for _ in range(5):
            lim.hit("attacker", 5, 3600)
        for i in range(150):
            lim.hit(f"k{i}", 1000, 0.0001 if i < 100 else 3600)
            time.sleep(0) 
        lim.hit("trigger", 5, 3600)
        assert lim.blocked("attacker", 5, 3600) is not None  # a live count survives
        assert len(lim._hits) <= 100
    finally:
        rl._MAX_KEYS = old


def test_the_session_query_is_valid_postgres_sql():
    from sqlalchemy.dialects import postgresql

    sql = str(auth_repo.session_statement(1, "abc").compile(dialect=postgresql.dialect()))
    assert "= ANY (employees.refresh_tokens)" in sql and "GROUP BY" in sql
