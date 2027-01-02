"""E4.4: the hash chain of workflow histories, the workflow filter, the CSV
export, and what is masked."""

import csv
import io
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from common.errors import AppError
from modules.audit import chain, repository, service
from modules.audit.dto import AuditExportQuery, AuditQuery
from modules.audit.model import AuditEvent
from modules.auth.dto import EmployeePrincipal
from modules.workflows.steps import record
from tests.conftest import employee_token

NOW = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
ADMIN = EmployeePrincipal(id=1, organisation_id=10, jti="t", is_admin=True, permissions=["audit:read"])
READER = EmployeePrincipal(id=2, organisation_id=10, jti="t", permissions=["audit:read"])


def run(**more):
    return SimpleNamespace(
        id=7, organisation_id=10, workflow_id=3, version=SimpleNamespace(number=1), submission_id=None,
        chain_seq=None, chain_hash=None, **more,
    )


def history(db, count=3):
    instance = run()
    events = [record(db, instance, "workflow.step", step=n) for n in range(1, count + 1)]
    for n, event in enumerate(events, 1):
        event.id = n
    return instance, events


def check(events, instance, now=None, started=None):
    now = now or datetime.now(timezone.utc)
    return chain.problems(
        events, head_seq=instance.chain_seq, head_hash=instance.chain_hash,
        started_at=started or events[0].occurred_at if events else started or now, now=now,
    )


def test_each_entry_follows_the_one_before(db):
    instance, events = history(db)
    assert [e.chain_seq for e in events] == [1, 2, 3]
    assert events[0].prev_hash is None and [e.prev_hash for e in events[1:]] == [e.hash for e in events[:2]]
    assert (instance.chain_seq, instance.chain_hash) == (3, events[-1].hash)
    assert check(events, instance) == []


def test_the_hash_survives_what_the_database_does_to_values():
    def event(**more):
        values = dict(
            organisation_id=10, entity_type="workflow_instance", entity_id=7, action="workflow.step", severity=2,
            actor_id=None, ip="2001:DB8:0:0:0:0:0:1", correlation_id=uuid.UUID(int=5),
            occurred_at=datetime(2027, 1, 1, 12, 0, 0, 120, tzinfo=timezone.utc), changes=None,
            data={"b": 1e20, "a": [1.5, -0.0]}, chain_seq=1, prev_hash=None,
        )
        return AuditEvent(**{**values, **more})

    back = event(
        ip="2001:db8::1", data={"a": [1.5, 0.0], "b": 10 ** 20},
        occurred_at=datetime(2027, 1, 1, 14, 0, 0, 120, tzinfo=timezone(timedelta(hours=2))),
    )
    assert chain.digest(event()) == chain.digest(back)
    assert chain.digest(event()) != chain.digest(event(actor_id=4))


@pytest.mark.parametrize("field,value", [
    ("data", {"step": 99}), ("actor_id", 5), ("organisation_id", 11), ("action", "workflow.instance_finished"),
    ("occurred_at", NOW),
])
def test_a_changed_entry_is_found(db, field, value):
    instance, events = history(db)
    setattr(events[1], field, value)
    assert ("changed", 2, 2) in check(events, instance, started=events[0].occurred_at)


def test_a_removed_entry_is_found_in_the_middle_and_at_the_end(db):
    instance, events = history(db)
    assert check([events[0], events[2]], instance) == [("missing", 2, None)]
    assert check(events[:2], instance) == [("missing", 3, None)]
    assert check([], instance) == [("missing", 1, None)]


def test_a_rewritten_entry_breaks_the_next_link_and_the_head(db):
    instance, events = history(db)
    events[1].data = {"step": 99}
    events[1].hash = chain.digest(events[1])
    assert check(events, instance) == [("broken_link", 3, 3)]
    events[2].data = {"step": 98}
    events[2].hash = chain.digest(events[2])
    assert ("head", 3, None) in check(events, instance)


def test_a_gap_old_enough_for_the_purge_is_accepted(db):
    instance, events = history(db)
    later = datetime.now(timezone.utc) + timedelta(days=366)  # info entries are kept 365 days
    assert check([events[0], events[2]], instance, now=later) == []
    assert check([], instance, now=later, started=events[0].occurred_at) == []


def test_the_check_records_a_finding_once_with_ids_only(db, monkeypatch):
    instance, events = history(db)
    events[1].data = {"step": 99}
    row = SimpleNamespace(
        id=7, organisation_id=10, chain_seq=3, chain_hash=instance.chain_hash, started_at=events[0].occurred_at,
    )
    batches, known = [[row]], set()
    monkeypatch.setattr(repository, "unchecked_runs", lambda db, **k: [7])
    monkeypatch.setattr(repository, "lock_unchecked_runs", lambda db, ids, **k: batches.pop(0))
    monkeypatch.setattr(repository, "chained_events", lambda db, ids, **k: events)
    monkeypatch.setattr(repository, "recorded_findings", lambda db, ids, **k: known)
    monkeypatch.setattr(repository, "chained_since", lambda db: events[0].occurred_at)
    monkeypatch.setattr(repository, "mark_checked", lambda db, ids, **k: None)
    before = len(db.added)
    assert chain.verify(db) == {"checked": 1, "found": 1}
    [finding] = db.added[before:]
    assert (finding.action, finding.severity, finding.organisation_id) == ("audit.tampering_found", 6, 10)
    assert finding.data == {"instance_id": 7, "event_id": 2, "seq": 2, "problem": "changed"}
    batches.append([row])
    known.add((10, 7, "changed", 2))
    assert chain.verify(db) == {"checked": 1, "found": 0}


# --- reading ------------------------------------------------------------------


def stored(**more):
    values = dict(
        id=1, occurred_at=NOW, organisation_id=10, severity=2, action="employee.updated", entity_type="employee",
        entity_id=5, actor_id=1, ip="10.0.0.1", correlation_id=uuid.UUID(int=1),
        changes={"email": ["a@x.co", "b@x.co"], "role_id": [1, 2]}, data={"title": "=HYPERLINK(1)"},
    )
    return AuditEvent(**{**values, **more})


@pytest.fixture
def log(monkeypatch):
    rows = [stored()]
    asked = []

    def list_events(db, **filters):
        asked.append(filters)
        return rows, None

    monkeypatch.setattr(repository, "list_events", list_events)
    monkeypatch.setattr(repository, "names", lambda db, **k: {"employee": {1: "=cmd"}})
    monkeypatch.setattr(repository, "has_workflow", lambda db, wf, org: (wf, org) == (3, 10))
    return asked


def page(db, reader, **query):
    return service.query(db, organisation_id=10, payload=AuditQuery(**query), reader=reader)


def test_an_admin_sees_the_values(db, log):
    [item] = page(db, ADMIN).items
    assert item.ip == "10.0.0.1" and item.correlation_id and not item.masked
    assert item.changes[0].new == "b@x.co"


def test_others_get_no_address_request_id_or_personal_value(db, log):
    [item] = page(db, READER).items
    assert item.masked and item.ip is None and item.correlation_id is None
    assert [(c.field, c.kind) for c in item.changes] == [("email", "hidden"), ("role_id", "value")]
    assert "x.co" not in item.model_dump_json()


def test_the_workflow_filter_is_of_the_callers_organisation(db, log):
    page(db, READER, workflow_id=3)
    assert log[-1]["workflow_id"] == 3 and log[-1]["organisation_id"] == 10
    for org, workflow in ((10, 4), (11, 3), (None, 3)):
        with pytest.raises(AppError) as refused:
            service.query(db, organisation_id=org, payload=AuditQuery(workflow_id=workflow))
        assert refused.value.status_code == 404


def test_the_export_is_the_list_as_csv_and_is_logged(db, log):
    body, truncated = service.export(db, employee=READER, payload=AuditExportQuery(actor_id=1, limit=1))
    assert body.startswith(b"\xef\xbb\xbf") and not truncated
    [row] = list(csv.DictReader(io.StringIO(body.decode("utf-8-sig"))))
    assert row["actor_name"] == "'=cmd" and row["ip"] == "" and row["masked"] == "True"
    assert "x.co" not in body.decode("utf-8-sig")
    assert log[-1]["organisation_id"] == 10 and log[-1]["actor_id"] == 1
    [logged] = [e for e in db.added if e.action == "audit.exported"]
    assert logged.data == {"actor_id": 1} and logged.organisation_id == 10


def test_the_export_stops_at_the_cap(db, log, monkeypatch):
    monkeypatch.setattr(service, "EXPORT_MAX_ROWS", 2)
    monkeypatch.setattr(repository, "list_events", lambda db, **k: ([stored()], "more"))
    body, truncated = service.export(db, employee=ADMIN, payload=AuditExportQuery())
    assert truncated and len(body.decode("utf-8-sig").splitlines()) == 3


def test_the_export_needs_audit_read(client):
    token = employee_token(id=3, organisation_id=10, permissions=[])
    assert client.get("/audit/export", headers=token).status_code in (401, 403)


def test_a_reviewer_s_reason_and_a_request_id_are_masked_in_data():
    from modules.audit import service
    from modules.audit.dto import AuditEventRead

    def item(**values):
        base = dict(id=1, occurred_at="2027-01-01T00:00:00Z", organisation_id=1, severity="info", action_label="x",
                    entity_id=1, actor_id=1, ip=None, correlation_id=None, changes=[])
        return AuditEventRead.model_construct(**(base | values))

    scored = item(action="submission.score_overridden", entity_type="submission", data={"form_id": 7, "reason": "40 to 75"})
    service._mask(scored, False)
    assert scored.data == {"form_id": 7} and scored.masked
    exported = item(action="audit.exported", entity_type=None, data={"correlation_id": "abc"})
    service._mask(exported, False)
    assert exported.data is None and exported.masked


def test_an_entry_put_in_without_a_hash_is_found(db, monkeypatch):
    instance, events = history(db)
    since = events[0].occurred_at
    stray = [record(db, run(), "workflow.step", step=1) for _ in range(3)]
    for n, (event, days) in enumerate(zip(stray, (-3, 0.5, 3)), 50):  # before the chain, while it was rolled out, after
        event.id, event.hash, event.chain_seq, event.occurred_at = n, None, None, since + timedelta(days=days)
    row = SimpleNamespace(id=7, organisation_id=10, chain_seq=3, chain_hash=instance.chain_hash, started_at=since)
    batches = [[row]]
    monkeypatch.setattr(repository, "unchecked_runs", lambda db, **k: [7])
    monkeypatch.setattr(repository, "lock_unchecked_runs", lambda db, ids, **k: batches.pop(0))
    monkeypatch.setattr(repository, "chained_events", lambda db, ids, **k: events + stray)
    monkeypatch.setattr(repository, "recorded_findings", lambda db, ids, **k: set())
    monkeypatch.setattr(repository, "chained_since", lambda db: since)
    monkeypatch.setattr(repository, "mark_checked", lambda db, ids, **k: None)
    before = len(db.added)
    assert chain.verify(db) == {"checked": 1, "found": 1}
    assert db.added[before].data == {"instance_id": 7, "event_id": 52, "seq": 52, "problem": "unchained"}


def test_a_cursor_holds_no_time(db):
    import base64
    cursor = repository.encode_cursor(SimpleNamespace(id=41, occurred_at=NOW))
    assert base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)) == b"41"
    for bad in ("nonsense", base64.urlsafe_b64encode(b"2027-01-01T00:00:00|41").decode()):
        with pytest.raises(ValueError):
            repository.decode_cursor(bad)
