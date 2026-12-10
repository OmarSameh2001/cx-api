"""E2.10 kiosks (T2.10.18, T2.10.19): set up by staff, paired with a code,
answering through the public-link rules, each response kept once."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from modules.audit.model import AuditEvent
from modules.forms import repository as forms_repo
from modules.kiosks import repository as kiosks_repo
from modules.kiosks import service as kiosks_service
from modules.kiosks.model import Kiosk
from modules.public_api import service as public_service
from modules.units import repository as units_repo
from tests.conftest import employee_token

ALL = ["kiosks:read", "kiosks:create", "kiosks:update", "kiosks:delete"]
ADMIN = employee_token(id=1, organisation_id=10, is_admin=True, permissions=ALL)
READER = employee_token(id=2, organisation_id=10, permissions=["kiosks:read"])
OTHER_ADMIN = employee_token(id=1, organisation_id=99, is_admin=True, permissions=ALL)
AT = datetime(2026, 12, 10, tzinfo=timezone.utc)


def _form(id=7, org=10, files=False, public=True):
    fields = [SimpleNamespace(type="file" if files else "text")]
    return SimpleNamespace(
        id=id, organisation_id=org, type="questionnaire", submitter_type=["customer"],
        public_token="tok" if public else None, created_by=1, name="Visit", settings={},
        _fields=fields,
    )


@pytest.fixture
def kiosks(monkeypatch):
    rows: dict[int, Kiosk] = {}
    forms = {7: _form(), 8: _form(id=8, org=99), 9: _form(id=9, files=True)}
    units = {
        5: SimpleNamespace(id=5, organisation_id=10, type="branch", is_active=True, name="Maadi"),
        6: SimpleNamespace(id=6, organisation_id=99, type="branch", is_active=True, name="Theirs"),
    }

    def add(db, row):
        row.id = 300 + len(rows)
        row.created_at = AT
        row.form, row.unit = forms.get(row.form_id), units.get(row.unit_id)
        rows[row.id] = row
        return row

    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: forms.get(fid))
    monkeypatch.setattr(kiosks_service, "published", lambda f: SimpleNamespace(fields=f._fields))
    monkeypatch.setattr(units_repo, "get_unit", lambda db, uid: units.get(uid))
    monkeypatch.setattr(kiosks_repo, "list_kiosks", lambda db, org: [r for r in rows.values() if r.organisation_id == org])
    monkeypatch.setattr(kiosks_repo, "get_kiosk", lambda db, kid: rows.get(kid))
    monkeypatch.setattr(kiosks_repo, "add", add)
    monkeypatch.setattr(kiosks_repo, "delete", lambda db, row: rows.pop(row.id))
    monkeypatch.setattr(kiosks_repo, "get_by_token_hash",
                        lambda db, h: next((r for r in rows.values() if r.token_hash == h), None))
    monkeypatch.setattr(kiosks_repo, "get_by_code_hash",
                        lambda db, h, lock=False: next((r for r in rows.values() if r.pairing_code_hash == h), None))
    return rows


def _create(client, headers=ADMIN, **over):
    body = {"name": "Front desk", "form_id": 7, "unit_id": 5, **over}
    return client.post("/kiosks", headers=headers, json=body)


def test_staff_set_up_a_kiosk_for_their_form_and_branch(client, db, kiosks):
    res = _create(client)
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["form_name"] == "Visit" and body["unit_name"] == "Maadi" and body["paired"] is False
    assert any(isinstance(o, AuditEvent) and o.action == "kiosk.created" for o in db.added)


@pytest.mark.parametrize("over, status, code", [
    ({"form_id": 8}, 404, "kiosks.form_not_found"),       # another organisation's form
    ({"unit_id": 6}, 404, "kiosks.branch_not_found"),     # another organisation's branch
    ({"form_id": 9}, 422, "kiosks.file_questions"),
])
def test_only_its_own_forms_and_branches(client, kiosks, over, status, code):
    res = _create(client, **over)
    assert res.status_code == status and code in res.text


def test_another_organisations_kiosk_is_not_found(client, kiosks):
    kid = _create(client).json()["id"]
    for method, path in (("get", f"/kiosks/{kid}"), ("patch", f"/kiosks/{kid}"),
                         ("post", f"/kiosks/{kid}/pairing"), ("delete", f"/kiosks/{kid}")):
        kwargs = {"json": {"name": "x"}} if method == "patch" else {}
        res = getattr(client, method)(path, headers=OTHER_ADMIN, **kwargs)
        assert res.status_code == 404, (method, path, res.text)
    assert client.get("/kiosks", headers=OTHER_ADMIN).json() == []


def test_reading_needs_no_more_than_kiosks_read(client, kiosks):
    _create(client)
    assert client.get("/kiosks", headers=READER).status_code == 200
    assert _create(client, headers=READER).status_code == 403


def test_a_code_pairs_one_tablet_once_and_a_new_code_unpairs_it(client, kiosks):
    kid = _create(client).json()["id"]
    code = client.post(f"/kiosks/{kid}/pairing", headers=ADMIN).json()["code"]
    assert len(code) == 8
    # typed in lower case with a space, it still works, once
    res = client.post("/public/kiosk/pair", json={"code": f"{code[:4].lower()} {code[4:]}"})
    assert res.status_code == 200, res.text
    token = res.json()["device_token"]
    assert client.post("/public/kiosk/pair", json={"code": code}).status_code == 404
    row = kiosks[kid]
    assert row.token_hash and token not in str(vars(row))  # only its hash is kept
    assert kiosks_service.device(None, token) is row
    client.post(f"/kiosks/{kid}/pairing", headers=ADMIN)
    with pytest.raises(Exception) as err:
        kiosks_service.device(None, token)
    assert "kiosks.unpaired" in str(err.value.__dict__)


def test_an_expired_code_does_not_pair(client, kiosks):
    kid = _create(client).json()["id"]
    code = client.post(f"/kiosks/{kid}/pairing", headers=ADMIN).json()["code"]
    kiosks[kid].pairing_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert client.post("/public/kiosk/pair", json={"code": code}).status_code == 404


def _paired(client, kiosks):
    kid = _create(client).json()["id"]
    code = client.post(f"/kiosks/{kid}/pairing", headers=ADMIN).json()["code"]
    token = client.post("/public/kiosk/pair", json={"code": code}).json()["device_token"]
    return kiosks[kid], {"X-Kiosk-Token": token}


def test_without_a_valid_token_the_tablet_gets_nothing(client, kiosks):
    assert client.get("/public/kiosk").status_code == 401
    assert client.get("/public/kiosk", headers={"X-Kiosk-Token": "nope"}).status_code == 401
    assert client.post("/public/kiosk/submit", headers={"X-Kiosk-Token": "nope"},
                       json={"answers": {}, "client_id": "abcdefgh"}).status_code == 401


def test_a_paused_kiosk_takes_nothing(client, kiosks):
    row, headers = _paired(client, kiosks)
    row.is_active = False
    assert client.get("/public/kiosk", headers=headers).status_code == 409


def test_a_response_is_about_the_kiosks_branch_and_kept_once(client, kiosks, monkeypatch):
    row, headers = _paired(client, kiosks)
    seen = {}
    stored = {}

    def submit_public(db, *, token, payload, kiosk, client_id, answered_at, ip=None):
        seen.update(token=token, kiosk=kiosk, client_id=client_id, answered_at=answered_at, payload=payload)
        stored[client_id] = SimpleNamespace(id=555)
        return stored[client_id], None, None

    monkeypatch.setattr(public_service, "submit_public", submit_public)
    monkeypatch.setattr(kiosks_repo, "received", lambda db, kid, cid: stored.get(cid) if kid == row.id else None)
    body = {"answers": {"1": "Good"}, "client_id": "resp-0001", "captcha_token": "x", "invite": "y",
            "answered_at": (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()}
    res = client.post("/public/kiosk/submit", headers=headers, json=body)
    assert res.status_code == 201, res.text
    assert res.json() == {"submission_id": 555, "duplicate": False}
    assert seen["token"] == "tok" and seen["kiosk"] is row and seen["client_id"] == "resp-0001"
    # what only a link carries is dropped; the answered time is kept
    assert seen["payload"].invite is None and seen["payload"].captcha_token is None
    assert seen["answered_at"] < datetime.now(timezone.utc) - timedelta(hours=2)
    # sent again (a lost reply, the offline queue): the same response
    seen.clear()
    again = client.post("/public/kiosk/submit", headers=headers, json=body)
    assert again.json() == {"submission_id": 555, "duplicate": True} and seen == {}


@pytest.mark.parametrize("when, code", [
    (timedelta(hours=1), "kiosks.answered_in_future"),
    (-timedelta(days=8), "kiosks.answered_too_long_ago"),
])
def test_an_unbelievable_answer_time_is_refused(client, kiosks, monkeypatch, when, code):
    _, headers = _paired(client, kiosks)
    monkeypatch.setattr(kiosks_repo, "received", lambda db, kid, cid: None)
    res = client.post("/public/kiosk/submit", headers=headers, json={
        "answers": {}, "client_id": "resp-0002", "answered_at": (datetime.now(timezone.utc) + when).isoformat()})
    assert res.status_code == 422 and code in res.text


def test_the_public_submit_takes_the_kiosks_branch_and_skips_the_captcha(monkeypatch):
    """submit_public itself: about the kiosk's branch, no CAPTCHA asked."""
    from modules.submissions import subject as subjects

    calls = {}
    monkeypatch.setattr(public_service, "_check_captcha", lambda *a: calls.setdefault("captcha", True))

    class Stop(Exception):
        pass

    def from_answers(db, form, answers, about):
        calls["about"] = about
        raise Stop

    live = SimpleNamespace(id=7, organisation_id=10, type="questionnaire", settings={"anonymous": True},
                           fields=[], sections=[])
    monkeypatch.setattr(public_service, "_get_form_for_public", lambda db, token: live)
    monkeypatch.setattr(public_service.behaviour, "ensure_taking_responses", lambda *a, **k: None)
    monkeypatch.setattr(public_service.behaviour, "is_anonymous", lambda f: True)
    monkeypatch.setattr(public_service.behaviour, "max_attempts", lambda f: 1)
    monkeypatch.setattr(public_service.submissions_service, "prefilled", lambda *a, **k: None)
    monkeypatch.setattr(public_service, "path_of", lambda *a: None)
    monkeypatch.setattr(public_service, "_prune_to_path", lambda f, a, p: a)
    monkeypatch.setattr(public_service, "validate_answer_values", lambda *a: None)
    monkeypatch.setattr(public_service.submissions_service, "check_lookup_answers", lambda *a: None)
    monkeypatch.setattr(public_service, "_validate_required", lambda *a: None)
    monkeypatch.setattr(subjects, "from_answers", from_answers)
    from modules.public_api.dto import PublicSubmitRequest

    with pytest.raises(Stop):
        public_service.submit_public(
            None, token="tok", payload=PublicSubmitRequest(answers={}),
            kiosk=SimpleNamespace(id=300, unit_id=5), client_id="resp-0003", answered_at=None,
        )
    # no device id needed on a one-response-each form, no CAPTCHA, the kiosk's branch
    assert "captcha" not in calls
    assert (calls["about"].unit_id, calls["about"].source) == (5, "kiosk")
