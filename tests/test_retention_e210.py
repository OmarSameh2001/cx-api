"""E2.10 data retention (T2.10.24): the admin's settings, the daily job
(delete and anonymise), a customer's export and erase, and that all of it
stays inside the token's organisation."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from common.worker.registry import JOBS
from modules.audit.model import AuditEvent
from modules.customers.model import Customer
from modules.files import service as files_service
from modules.organisations.model import Organisation
from modules.workflows import table_erasure
from modules.retention import repository as repo
from modules.retention import service
from tests.conftest import employee_token

ADMIN = employee_token(id=1, organisation_id=10, is_admin=True)
STAFF = employee_token(id=2, organisation_id=10, permissions=["customers:read", "customers:update"])
OTHER_ADMIN = employee_token(id=1, organisation_id=99, is_admin=True)
NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)


def _org(id=10, days=None, action="anonymise"):
    return Organisation(id=id, name="Acme", retention_days=days, retention_action=action)


def _customer(id=5, org=10, email="a@b.io"):
    return Customer(
        id=id, organisation_id=org, first_name="Ann", last_name="Lee", email=email,
        phone="123", external_id="X1", gender="f",
    )


def _submission(id, customer_id=None, answers=None):
    return SimpleNamespace(
        id=id, form_id=7, form_version_id=3, customer_id=customer_id, contact={"email": "a@b.io"},
        respondent_key="k", hidden_fields={"a": 1}, review_reason="spam", anonymised_at=None,
        answers=answers if answers is not None else {"1": "Ann wrote this", "2": "yes", "3": {"file_id": 9}},
        grading={"questions": {"1": {"points": 2, "comment": "good", "by": 4}}, "override": {"score": 80, "reason": "r", "by": 4}},
        status="submitted", started_at=NOW, submitted_at=NOW, score=70, review_status=None,
        form=SimpleNamespace(name="Visit"),
    )


@pytest.fixture
def world(monkeypatch):
    """A stubbed repository over two organisations; records what it was asked."""
    w = SimpleNamespace(
        orgs={10: _org(10, days=90), 99: _org(99)},
        customers={5: _customer(5, 10), 6: _customer(6, 99, "c@d.io")},
        subs={}, calls=[], deleted_files=[], remaining=set(),
    )

    def tracked(name, fn):
        def run(db, **kw):
            w.calls.append((name, kw))
            return fn(**kw)
        monkeypatch.setattr(repo, name, run)

    tracked("get_organisation", lambda organisation_id: w.orgs.get(organisation_id))
    tracked("get_customer", lambda organisation_id, customer_id: (
        c if (c := w.customers.get(customer_id)) and c.organisation_id == organisation_id else None))
    tracked("due_submission_ids", lambda **kw: [] if getattr(w, "_drained", False) else [s for s in sorted(w.subs)])
    tracked("customer_submission_ids", lambda organisation_id, customer_id: [
        i for i, s in w.subs.items() if s.customer_id == customer_id and organisation_id == 10])
    tracked("load_submissions", lambda organisation_id, ids: [w.subs[i] for i in ids])
    tracked("customer_ids_of", lambda organisation_id, ids: {w.subs[i].customer_id for i in ids} - {None})
    tracked("delete_submissions", lambda organisation_id, ids: [w.subs.pop(i) for i in ids] and len(ids))
    tracked("delete_values", lambda **kw: 0)
    tracked("clear_workflow_data", lambda **kw: None)
    tracked("delete_workflow_messages", lambda **kw: None)
    tracked("delete_events_of_removed_responses", lambda: 3)
    tracked("customers_without_responses", lambda organisation_id, customer_ids: [
        w.customers[c] for c in sorted(customer_ids)
        if w.customers[c].organisation_id == organisation_id and c not in w.remaining
        and not any(s.customer_id == c for s in w.subs.values())])
    tracked("delete_assignments", lambda **kw: 0)
    tracked("delete_deliveries_to", lambda **kw: 0)
    tracked("assignments_of", lambda **kw: [])
    tracked("files_of_submissions", lambda **kw: [])
    tracked("organisation_ids_with_retention", lambda: [i for i, o in w.orgs.items() if o.retention_days])
    monkeypatch.setattr(table_erasure, "erase", lambda db, **kw: w.calls.append(("erase_rows", kw)))
    monkeypatch.setattr(files_service, "delete_attached",
                        lambda db, attached_type, attached_ids: w.deleted_files.extend(attached_ids))
    fields = [SimpleNamespace(id=1, type="long_text", question="Why"), SimpleNamespace(id=2, type="boolean", question="Ok"),
              SimpleNamespace(id=3, type="file", question="Photo")]
    monkeypatch.setattr(service.dashboard_snapshots, "forget", lambda db, organisation_id, older_than=None: w.calls.append(("forget_snapshots", organisation_id)))
    monkeypatch.setattr(service, "as_answered", lambda s: SimpleNamespace(fields=fields))
    monkeypatch.setattr(service, "_now", lambda: NOW)
    return w


def _audits(db, action):
    return [e for e in db.added if isinstance(e, AuditEvent) and e.action == action]


# --- settings ------------------------------------------------------------------------


def test_settings_are_admin_only(client, world):
    assert client.get("/retention/settings", headers=STAFF).status_code == 403
    body = client.put("/retention/settings", json={"retention_days": 90}, headers=STAFF)
    assert body.status_code == 403 and body.json()["error"] == "retention.admin_only"
    ar = client.get("/retention/settings", headers={**STAFF, "Accept-Language": "ar"})
    assert ar.status_code == 403 and "مسؤول المؤسسة" in ar.json()["detail"]


def test_admin_reads_and_saves_own_organisations_settings(client, db, world):
    assert client.get("/retention/settings", headers=ADMIN).json() == {"retention_days": 90, "retention_action": "anonymise"}
    # an organisation in the body or query is ignored: the token's one is changed
    r = client.put("/retention/settings?organisation_id=99", json={"retention_days": 365, "retention_action": "delete", "organisation_id": 99}, headers=ADMIN)
    assert r.status_code == 200 and r.json() == {"retention_days": 365, "retention_action": "delete"}
    assert world.orgs[10].retention_days == 365 and world.orgs[99].retention_days is None
    [entry] = _audits(db, "organisation.retention_changed")
    assert entry.organisation_id == 10 and set(entry.changes) == {"retention_days", "retention_action"}


def test_other_admin_changes_only_their_own(client, world):
    client.put("/retention/settings", json={"retention_days": 30}, headers=OTHER_ADMIN)
    assert world.orgs[99].retention_days == 30 and world.orgs[10].retention_days == 90


@pytest.mark.parametrize("body", [{"retention_days": 7}, {"retention_days": 99999}, {"retention_action": "burn"}])
def test_bad_settings_are_refused(client, world, body):
    assert client.put("/retention/settings", json=body, headers=ADMIN).status_code == 422


def test_no_days_keeps_for_ever(client, world):
    r = client.put("/retention/settings", json={"retention_days": None}, headers=ADMIN)
    assert r.json()["retention_days"] is None


# --- the job -------------------------------------------------------------------------


def test_job_is_scheduled_daily():
    job = JOBS["retention.apply"]
    assert job.every_seconds == 86400


def test_no_period_does_nothing(db, world):
    world.subs = {1: _submission(1)}
    result = service.apply_for_organisation(db, 99, now=NOW)
    assert result.model_dump() == {"responses_deleted": 0, "responses_anonymised": 0, "customers_deleted": 0, "customers_anonymised": 0}
    assert not any(c[0] == "due_submission_ids" for c in world.calls)


def test_cutoff_and_organisation_come_from_the_organisation(db, world, monkeypatch):
    seen = []
    monkeypatch.setattr(repo, "due_submission_ids", lambda db, **kw: seen.append(kw) or [])
    service.apply_for_organisation(db, 10, now=NOW)
    assert seen[0]["organisation_id"] == 10 and seen[0]["cutoff"] == NOW - timedelta(days=90)
    assert seen[0]["only_not_anonymised"] is True


def test_anonymise_keeps_statistics_and_drops_people(db, world, monkeypatch):
    world.subs = {1: _submission(1, customer_id=5), 2: _submission(2)}
    first = [True]
    monkeypatch.setattr(repo, "due_submission_ids", lambda db, **kw: ([1, 2] if first.pop() else []) if first else [])
    result = service.apply_for_organisation(db, 10, now=NOW)
    for s in world.subs.values():
        assert s.answers == {"2": "yes"}  # text and file answers gone, the choice stays
        assert s.customer_id is None and s.contact is None and s.respondent_key is None
        assert s.hidden_fields is None and s.review_reason is None and s.anonymised_at == NOW
        assert s.grading["questions"]["1"] == {"points": 2}
        assert s.grading["override"] == {"score": 80}
        assert s.score == 70
    assert world.deleted_files == [1, 2]
    # and what the workflows they started had copied
    assert ("clear_workflow_data", {"organisation_id": 10, "submission_ids": [1, 2]}) in world.calls
    assert ("delete_workflow_messages", {"organisation_id": 10, "submission_ids": [1, 2]}) in world.calls
    assert result.responses_anonymised == 2 and result.customers_anonymised == 1
    c = world.customers[5]
    assert (c.first_name, c.email, c.phone, c.external_id, c.gender) == ("Anonymised", "erased-5@anonymised.invalid", None, None, None)
    # the other organisation's customer is untouched
    assert world.customers[6].email == "c@d.io"
    [entry] = _audits(db, "retention.applied")
    assert entry.organisation_id == 10 and "a@b.io" not in str(entry.data)
    assert entry.data["responses_anonymised"] == 2


def test_customer_with_newer_responses_is_kept(db, world, monkeypatch):
    world.subs = {1: _submission(1, customer_id=5)}
    world.remaining = {5}
    ids = [[1], []]
    monkeypatch.setattr(repo, "due_submission_ids", lambda db, **kw: ids.pop(0))
    result = service.apply_for_organisation(db, 10, now=NOW)
    assert result.customers_anonymised == 0 and world.customers[5].first_name == "Ann"


def test_delete_removes_responses_files_and_customer(db, world, monkeypatch):
    world.orgs[10].retention_action = "delete"
    world.subs = {1: _submission(1, customer_id=5), 2: _submission(2)}
    ids = [[1, 2], []]
    monkeypatch.setattr(repo, "due_submission_ids", lambda db, **kw: ids.pop(0))
    deleted = []
    monkeypatch.setattr(world.customers[5], "id", 5)
    db_delete = db.delete
    db.delete = lambda obj: (deleted.append(obj), db_delete(obj))
    result = service.apply_for_organisation(db, 10, now=NOW)
    assert world.subs == {} and world.deleted_files == [1, 2]
    assert result.responses_deleted == 2 and result.customers_deleted == 1
    assert deleted == [world.customers[5]]
    assert world.customers[6].first_name == "Ann"
    [entry] = _audits(db, "retention.applied")
    assert entry.data["action"] == "delete"


@pytest.mark.parametrize("mode", ["delete", "anonymise"])
def test_erasing_a_customer_deletes_the_messages_that_quote_their_answers(client, world, mode):
    world.subs = {1: _submission(1, customer_id=5), 2: _submission(2)}
    assert client.post("/retention/customers/5/erase", json={"mode": mode}, headers=ADMIN).status_code == 200
    names = [name for name, _ in world.calls]
    assert ("delete_workflow_messages", {"organisation_id": 10, "submission_ids": [1]}) in world.calls
    # after the response is written or deleted: a step still at it is waited for
    before = "delete_submissions" if mode == "delete" else "clear_workflow_data"
    assert names.index(before) < names.index("delete_workflow_messages")
    # what it wrote into data tables goes first: that is known by what this removes
    assert ("erase_rows", {"organisation_id": 10, "submission_ids": [1]}) in world.calls
    assert names.index("erase_rows") < names.index(before)


def test_job_continues_after_one_organisation_fails(db, world, monkeypatch):
    world.orgs[99].retention_days = 30
    ran = []

    def apply(db_, organisation_id, **kw):
        ran.append(organisation_id)
        if organisation_id == 10:
            raise ValueError("boom")
        return service.RetentionRunResult(responses_deleted=1)

    monkeypatch.setattr(service, "apply_for_organisation", apply)
    with pytest.raises(RuntimeError, match=r"\[10\]"):
        service.apply_retention(db)
    assert ran == [10, 99] and db.rollbacks == 1
    assert ("delete_events_of_removed_responses", {}) in world.calls  # all the same


def test_the_job_removes_the_events_also_without_a_period(db, world):
    """A customer erased on request may be of an organisation that set none."""
    for org in world.orgs.values():
        org.retention_days = None
    assert service.apply_retention(db) == {"events_deleted": 3}
    assert db.commits == 1


def test_audit_entries_are_never_touched():
    # retention has no code path that deletes audit rows
    import inspect
    assert "AuditEvent" not in inspect.getsource(repo)
    assert "audit.purge" not in inspect.getsource(service)


# --- one customer --------------------------------------------------------------------


def test_export_and_erase_are_admin_only(client, world):
    assert client.get("/retention/customers/5/export", headers=STAFF).status_code == 403
    assert client.post("/retention/customers/5/erase", json={}, headers=STAFF).status_code == 403
    assert world.customers[5].first_name == "Ann"


def test_other_organisations_customer_is_a_404(client, world):
    r = client.get("/retention/customers/6/export", headers=ADMIN)
    assert r.status_code == 404 and r.json()["error"] == "customers.not_found"
    r = client.post("/retention/customers/6/erase", json={"mode": "delete"}, headers=ADMIN)
    assert r.status_code == 404
    assert world.customers[6].first_name == "Ann" and world.customers[6].email == "c@d.io"
    # and the lookup used the token's organisation
    assert all(kw["organisation_id"] == 10 for name, kw in world.calls if name == "get_customer")
    # a missing one looks the same
    assert client.get("/retention/customers/12345/export", headers=ADMIN).status_code == 404


def test_export_holds_everything_and_is_logged(client, db, world):
    world.subs = {1: _submission(1, customer_id=5)}
    r = client.get("/retention/customers/5/export", headers=ADMIN)
    assert r.status_code == 200
    body = r.json()
    assert body["customer"]["email"] == "a@b.io" and body["customer"]["phone"] == "123"
    [resp] = body["responses"]
    assert resp["form"] == "Visit" and resp["contact"] == {"email": "a@b.io"}
    assert {a["question"]: a["answer"] for a in resp["answers"]}["Why"] == "Ann wrote this"
    [entry] = _audits(db, "customer.exported")
    assert entry.organisation_id == 10 and entry.entity_id == 5 and "a@b.io" not in str(entry.data)


def test_erase_defaults_to_the_organisations_action(client, db, world):
    world.orgs[10].retention_action = "delete"
    world.subs = {1: _submission(1, customer_id=5)}
    r = client.post("/retention/customers/5/erase", json={}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["mode"] == "delete"
    assert world.subs == {} and r.json()["responses_deleted"] == 1 and r.json()["customers_deleted"] == 1
    [entry] = _audits(db, "customer.erased")
    assert entry.severity == 4 and entry.entity_id == 5


def test_erase_can_anonymise_a_customer_without_responses(client, world):
    r = client.post("/retention/customers/5/erase", json={"mode": "anonymise"}, headers=ADMIN)
    assert r.json()["customers_anonymised"] == 1 and world.customers[5].email == "erased-5@anonymised.invalid"
    # asking again is harmless
    again = client.post("/retention/customers/5/erase", json={"mode": "anonymise"}, headers=ADMIN)
    assert again.status_code == 200 and again.json()["customers_anonymised"] == 0
