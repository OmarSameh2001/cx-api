"""Password reset and change (modules/passwords): the signed link, "forgot"
that never says whether an account exists, reset and change ending sessions,
the admin's "send a reset link", and isolation between organisations."""

import time
from types import SimpleNamespace

import pytest

from common.services import signing
from config import PasswordsEnv
from modules.audit.model import AuditEvent
from modules.auth import repository as auth_repo
from modules.auth import service as auth_service
from modules.auth.service import hash_password, verify_password
from modules.employees import repository as employees_repo
from modules.employees import service as employees_service
from modules.employees.model import Employee
from modules.notifications import service as notifications
from modules.passwords import repository, service
from tests.conftest import employee_token

MINE, THEIRS = 10, 20
OLD = "old-password-1"
NEW = "brand-new-pw-2"


def _code(res):
    return res.json().get("error")


def _person(id=7, org=MINE, **over):
    data = dict(
        id=id, organisation_id=org, unit_id=1, role_id=None, first_name="Mona", last_name="Ali",
        username=f"u{id}", email=f"u{id}@x.co", password=hash_password(OLD), is_active=True,
        refresh_tokens=["s1", "s2", "keep"], assigned_units=[],
    )
    data.update(over)
    return Employee(**data)


@pytest.fixture
def mail(monkeypatch):
    """Records what is queued instead of touching the database."""
    sent = []
    monkeypatch.setattr(notifications, "notify", lambda db, **kw: sent.append(kw) or ([], []))
    monkeypatch.setattr(service, "send_pending_emails", lambda: None)
    return sent


@pytest.fixture
def people(monkeypatch):
    table = {}
    monkeypatch.setattr(repository, "get_locked", lambda db, eid: table.get(eid))
    monkeypatch.setattr(employees_repo, "get_employee", lambda db, eid: table.get(eid))
    monkeypatch.setattr(auth_repo, "get_employee_by_email",
                        lambda db, email: next((p for p in table.values() if p.email == email.strip().lower()), None))
    return table


def _audit(db):
    return [a.action for a in db.added if isinstance(a, AuditEvent)]


# --- the token ------------------------------------------------------------------------


def test_a_token_is_for_one_account_and_one_password():
    person = _person()
    token = service.make_token(person)
    body = signing.verify(token, purpose=service.PURPOSE, secret=PasswordsEnv.PASSWORD_RESET_SECRET)
    assert body["e"] == 7 and body["f"] == service._fingerprint(person)
    person.password = hash_password(NEW)
    assert body["f"] != service._fingerprint(person)  # used: the fingerprint moved on
    person.is_active = False
    assert body["f"] != service._fingerprint(person)


def test_a_reset_token_is_never_an_access_token_and_the_other_way_round():
    import jwt

    token = service.make_token(_person())
    with pytest.raises(jwt.PyJWTError):
        auth_service.decode_access_token(token)
    access = auth_service._encode_access_token({"principal": "employee", "id": 7, "jti": "x"})
    assert signing.verify(access, purpose=service.PURPOSE, secret=PasswordsEnv.PASSWORD_RESET_SECRET) is None
    other_purpose = signing.sign({"e": 7, "f": "x"}, purpose="sso-link", secret=PasswordsEnv.PASSWORD_RESET_SECRET,
                                 expires_at=time.time() + 60)
    assert signing.verify(other_purpose, purpose=service.PURPOSE, secret=PasswordsEnv.PASSWORD_RESET_SECRET) is None


def test_the_token_lives_the_configured_time(monkeypatch):
    monkeypatch.setattr(PasswordsEnv, "PASSWORD_RESET_TOKEN_MINUTES", 1)
    token = service.make_token(_person(), now=time.time() - 120)
    assert signing.verify(token, purpose=service.PURPOSE, secret=PasswordsEnv.PASSWORD_RESET_SECRET) is None


# --- forgot ---------------------------------------------------------------------------


def test_forgot_answers_the_same_for_a_known_and_an_unknown_email(client, people, monkeypatch):
    people[7] = _person()
    started = []
    monkeypatch.setattr(service, "send_reset_link_to", lambda employee_id, ip: started.append(employee_id))
    known = client.post("/passwords/forgot", json={"email": "u7@x.co"})
    unknown = client.post("/passwords/forgot", json={"email": "nobody@x.co"})
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json() == {"accepted": True}
    assert started == [7]  # only the real account gets an email


def test_forgot_gives_its_connection_back_before_the_email_is_made(client, db, people, monkeypatch):
    """The request's session outlives the background task, which opens one of
    its own: holding both, five requests at once would block each other."""
    people[7] = _person()
    ended = []
    monkeypatch.setattr(service, "send_reset_link_to", lambda employee_id, ip: ended.append(db.rollbacks))
    assert client.post("/passwords/forgot", json={"email": "u7@x.co"}).status_code == 202
    assert ended == [1]


def test_forgot_needs_no_sign_in_and_skips_a_disabled_account(client, people, monkeypatch):
    people[7] = _person(is_active=False)
    started = []
    monkeypatch.setattr(service, "send_reset_link_to", lambda employee_id, ip: started.append(employee_id))
    assert client.post("/passwords/forgot", json={"email": "u7@x.co"}).status_code == 202
    assert started == []


def test_forgot_per_email_limit_stays_silent_and_per_ip_limit_is_a_429(client, people, monkeypatch):
    people[7] = _person()
    started = []
    monkeypatch.setattr(service, "send_reset_link_to", lambda employee_id, ip: started.append(employee_id))
    monkeypatch.setattr(PasswordsEnv, "PASSWORD_FORGOTS_PER_HOUR_PER_EMAIL", 2)
    monkeypatch.setattr(PasswordsEnv, "PASSWORD_FORGOTS_PER_HOUR_PER_IP", 4)
    for _ in range(3):
        assert client.post("/passwords/forgot", json={"email": "u7@x.co"}).status_code == 202
    assert started == [7, 7]  # the third answered the same, sent nothing
    assert client.post("/passwords/forgot", json={"email": "other@x.co"}).status_code == 202
    assert client.post("/passwords/forgot", json={"email": "other@x.co"}).status_code == 429


def test_the_link_is_queued_in_the_employees_language_with_an_audit_entry(db, people, mail, monkeypatch):
    person = _person(preferred_locale="ar")
    people[7] = person
    monkeypatch.setattr(notifications, "deliver_due", lambda db, limit=None: {})
    service.send_reset_link_to(7, "1.2.3.4")
    (queued,) = mail
    assert queued["recipient_ids"] == [7] and queued["organisation_id"] == MINE
    assert queued["template"] == "password.reset" and queued["channels"] == ("email",)
    assert queued["link"].startswith("/reset-password?token=")
    token = queued["link"].split("token=", 1)[1]
    assert signing.verify(token, purpose=service.PURPOSE, secret=PasswordsEnv.PASSWORD_RESET_SECRET)["e"] == 7
    assert _audit(db) == ["auth.password_reset_requested"] and db.commits == 1


# --- reset ----------------------------------------------------------------------------


def test_reset_sets_the_password_ends_every_session_and_the_link_dies(client, db, people, mail):
    person = people[7] = _person()
    token = service.make_token(person)
    res = client.post("/passwords/reset", json={"token": token, "password": NEW})
    assert res.status_code == 200 and res.json() == {"ok": True, "revoked": 3}
    assert verify_password(NEW, person.password) and not verify_password(OLD, person.password)
    assert person.refresh_tokens == []
    assert _audit(db) == ["auth.password_reset"] and db.commits == 1
    assert mail[0]["template"] == "password.changed"
    again = client.post("/passwords/reset", json={"token": token, "password": "another-pw-3"})
    assert again.status_code == 400 and _code(again) == "passwords.invalid_token"
    assert verify_password(NEW, person.password)


@pytest.mark.parametrize("make", ["junk", "expired", "disabled", "unknown", "other_key"])
def test_a_bad_link_is_refused_with_one_answer(client, db, people, mail, make):
    person = people[7] = _person()
    token = {
        "junk": "not-a-token",
        "expired": service.make_token(person, now=time.time() - 7200),
        "disabled": service.make_token(person),
        "unknown": service.make_token(_person(id=99)),
        "other_key": signing.sign({"e": 7, "f": service._fingerprint(person)}, purpose=service.PURPOSE,
                                  secret="another-secret", expires_at=time.time() + 600),
    }[make]
    if make == "disabled":
        person.is_active = False
    before, sessions = person.password, list(person.refresh_tokens)  # (disabling already ended them)
    res = client.post("/passwords/reset", json={"token": token, "password": NEW})
    assert res.status_code == 400 and _code(res) == "passwords.invalid_token"
    assert person.password == before and person.refresh_tokens == sessions
    assert db.commits == 0 and mail == []


@pytest.mark.parametrize("password, code", [("short", "passwords.too_short"), ("é" * 40, "passwords.too_long")])
def test_reset_applies_the_password_rules(client, people, mail, password, code):
    person = people[7] = _person()
    res = client.post("/passwords/reset", json={"token": service.make_token(person), "password": password})
    assert res.status_code == 422 and _code(res) == code
    assert verify_password(OLD, person.password)


def test_reset_is_rate_limited_per_ip(client, people, monkeypatch):
    monkeypatch.setattr(PasswordsEnv, "PASSWORD_RESETS_PER_MINUTE_PER_IP", 2)
    for _ in range(2):
        assert client.post("/passwords/reset", json={"token": "x", "password": NEW}).status_code == 400
    assert client.post("/passwords/reset", json={"token": "x", "password": NEW}).status_code == 429


def test_a_reset_token_from_another_organisation_changes_only_its_own_account(client, people, mail):
    mine, theirs = people[7], people[8] = _person(7), _person(8, org=THEIRS)
    client.post("/passwords/reset", json={"token": service.make_token(theirs), "password": NEW})
    assert verify_password(NEW, theirs.password) and verify_password(OLD, mine.password)


# --- change ---------------------------------------------------------------------------


def _me(**kw):
    return employee_token(id=7, organisation_id=MINE, **kw)


def test_change_needs_a_session(client):
    res = client.post("/passwords/change", json={"current_password": OLD, "new_password": NEW})
    assert res.status_code == 401


def test_change_keeps_this_session_and_ends_the_others(client, db, people, mail):
    headers = _me()
    jti = auth_service.decode_access_token(headers["Authorization"].split()[1])["jti"]
    person = people[7] = _person(refresh_tokens=["s1", jti, "s2"])
    res = client.post("/passwords/change", headers=headers, json={"current_password": OLD, "new_password": NEW})
    assert res.status_code == 200 and res.json() == {"ok": True, "revoked": 2}
    assert person.refresh_tokens == [jti] and verify_password(NEW, person.password)
    assert _audit(db) == ["auth.password_changed"] and mail[0]["template"] == "password.changed"


def test_change_refuses_a_wrong_current_password_and_counts_it(client, db, people, mail, monkeypatch):
    monkeypatch.setattr(PasswordsEnv, "PASSWORD_CHANGE_FAILURES", 2)
    person = people[7] = _person()
    body = {"current_password": "wrong-one", "new_password": NEW}
    for _ in range(2):
        res = client.post("/passwords/change", headers=_me(), json=body)
        assert res.status_code == 400 and _code(res) == "passwords.wrong_current"
    # now even the right one is refused until the window passes
    res = client.post("/passwords/change", headers=_me(), json={"current_password": OLD, "new_password": NEW})
    assert res.status_code == 429
    assert verify_password(OLD, person.password) and person.refresh_tokens == ["s1", "s2", "keep"]


def test_change_refuses_the_same_or_a_weak_password(client, people, mail):
    people[7] = _person()
    same = client.post("/passwords/change", headers=_me(), json={"current_password": OLD, "new_password": OLD})
    assert same.status_code == 400 and _code(same) == "passwords.same_password"
    weak = client.post("/passwords/change", headers=_me(), json={"current_password": OLD, "new_password": "abc"})
    assert weak.status_code == 422 and _code(weak) == "passwords.too_short"


def test_change_only_touches_the_callers_own_account(client, people, mail):
    mine, other = people[7], people[8] = _person(7), _person(8, org=THEIRS)
    client.post("/passwords/change", headers=_me(), json={"current_password": OLD, "new_password": NEW})
    assert verify_password(NEW, mine.password) and verify_password(OLD, other.password)


# --- the admin's "send a reset link" ----------------------------------------------------


def _admin(**kw):
    return employee_token(id=1, organisation_id=MINE, is_admin=True, unit_id=1, assigned_unit_ids=[1],
                          permissions=["employees:update"], **kw)


def test_the_admin_link_needs_employees_update(client, people, mail):
    people[7] = _person()
    res = client.post("/passwords/employees/7/reset-link",
                      headers=employee_token(id=1, organisation_id=MINE, permissions=["employees:read"]))
    assert res.status_code == 403 and mail == []
    assert client.post("/passwords/employees/7/reset-link").status_code == 401


def test_the_admin_link_queues_an_email_to_that_employee_only(client, db, people, mail):
    people[7] = _person()
    res = client.post("/passwords/employees/7/reset-link", headers=_admin())
    assert res.status_code == 200 and res.json() == {"sent": True}
    (queued,) = mail
    assert queued["recipient_ids"] == [7] and queued["template"] == "password.reset"
    assert _audit(db) == ["auth.password_reset_link_sent"] and db.commits == 1
    assert "link" not in res.text and "token" not in res.text  # the admin never sees the link


def test_the_admin_link_for_another_organisations_employee_is_404(client, db, people, mail):
    people[8] = _person(8, org=THEIRS)
    res = client.post("/passwords/employees/8/reset-link", headers=_admin())
    assert res.status_code == 404 and _code(res) == "employees.not_found"
    assert client.post("/passwords/employees/999/reset-link", headers=_admin()).status_code == 404
    assert mail == [] and db.commits == 0


def test_the_admin_link_for_an_employee_outside_the_admins_units_is_404(client, people, mail):
    people[7] = _person(unit_id=2)
    assert client.post("/passwords/employees/7/reset-link", headers=_admin()).status_code == 404
    assert mail == []


def _stub_roles(monkeypatch, *, is_system, holds):
    monkeypatch.setattr(employees_service, "ensure_role_in_organisation",
                        lambda db, role_id, org: SimpleNamespace(is_system=is_system))
    monkeypatch.setattr(employees_service, "permission_keys", lambda role: holds)


def _hr():
    return employee_token(id=4, organisation_id=MINE, role_id=4, unit_id=1, assigned_unit_ids=[1],
                          permissions=["employees:update", "employees:read"])


def test_someone_cannot_send_a_link_to_an_account_stronger_than_theirs(client, people, mail, monkeypatch):
    people[7] = _person(role_id=3)
    _stub_roles(monkeypatch, is_system=False, holds={"forms:delete", "employees:update"})
    res = client.post("/passwords/employees/7/reset-link", headers=_hr())
    assert res.status_code == 403 and _code(res) == "employees.stronger_account" and mail == []
    _stub_roles(monkeypatch, is_system=True, holds=set())
    res = client.post("/passwords/employees/7/reset-link", headers=_hr())
    assert res.status_code == 403 and _code(res) == "employees.admin_admin_only" and mail == []


def test_someone_can_send_a_link_to_an_account_no_stronger_than_theirs(client, people, mail, monkeypatch):
    people[7] = _person(role_id=5)
    _stub_roles(monkeypatch, is_system=False, holds={"employees:read"})
    assert client.post("/passwords/employees/7/reset-link", headers=_hr()).status_code == 200
    assert len(mail) == 1


def test_the_admin_link_refuses_a_disabled_account_and_is_limited(client, people, mail, monkeypatch):
    people[7] = _person(is_active=False)
    res = client.post("/passwords/employees/7/reset-link", headers=_admin())
    assert res.status_code == 409 and _code(res) == "passwords.account_inactive" and mail == []
    people[7].is_active = True
    monkeypatch.setattr(PasswordsEnv, "PASSWORD_ADMIN_LINKS_PER_HOUR_PER_EMPLOYEE", 1)
    assert client.post("/passwords/employees/7/reset-link", headers=_admin()).status_code == 200
    again = client.post("/passwords/employees/7/reset-link", headers=_admin())
    assert again.status_code == 429 and _code(again) == "passwords.link_limit"


# --- the catalogue ----------------------------------------------------------------------


def test_every_password_message_and_template_exists_in_both_languages():
    from common import i18n
    from modules.notifications import templates

    for code in ("invalid_token", "too_short", "too_long", "wrong_current", "same_password",
                 "account_inactive", "link_limit"):
        assert i18n.t(f"passwords.{code}", "ar", min=6, max=72) != f"passwords.{code}"
        assert i18n.t(f"passwords.{code}", "en", min=6, max=72) != i18n.t(f"passwords.{code}", "ar", min=6, max=72)
    for key in ("password.reset", "password.changed"):
        assert templates.render(key, {"name": "Mona", "minutes": 60}, "ar").body != \
            templates.render(key, {"name": "Mona", "minutes": 60}, "en").body
