"""E2.6: emailing assigned customers their personal links (T2.6.2), and
tracking each one sent, opened and answered. Nothing crosses organisations."""

from datetime import datetime, timedelta, timezone

import pytest

from common.services import messaging
from common.services.messaging import MessagingError, SendResult
from modules.audit.model import AuditEvent
from modules.customer_assignments import repository as repo
from modules.customer_assignments import service
from modules.customer_assignments.model import FormCustomerAssignment
from modules.customers import repository as customers_repo
from modules.customers.model import Customer
from modules.forms import behaviour
from modules.forms import repository as forms_repo
from modules.notifications import repository as notifications_repo
from modules.notifications import service as notifications
from modules.notifications.model import NotificationDelivery
from modules.organisations.model import Organisation
from modules.submissions import repository as subs_repo
from tests.conftest import employee_token, make_form

ADMIN = employee_token(id=1, organisation_id=10, is_admin=True, permissions=["customers:read"])
OTHER_ORG = employee_token(id=80, organisation_id=20, is_admin=True, permissions=["customers:read"])
URL = "/forms/7/customer-assignments/invitations"


@pytest.fixture
def form(monkeypatch):
    form = make_form(type="questionnaire", name="Branch\nvisit", max_attempts=None, time_limit_minutes=None)
    form.organisations = Organisation(id=10, name="Acme")
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form if fid == 7 else None)
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda db, t: form if t == "tok" else None)
    return form


@pytest.fixture
def rows(monkeypatch, form):
    """Three assignments of form 7 in organisation 10, ids 301-303."""
    people = {
        i: Customer(id=i, organisation_id=10, first_name=f"C{i}", last_name="X", email=f"c{i}@acme.io") for i in (1, 2, 3)
    }
    found = {}
    for i, customer in people.items():
        a = FormCustomerAssignment(
            id=300 + i, organisation_id=10, form_id=7, customer_id=i, assigned_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
            email_count=0,
        )
        a.customer, a.form = customer, form
        found[a.id] = a

    def mine(organisation_id, form_id):
        return [a for a in found.values() if a.organisation_id == organisation_id and a.form_id == form_id]

    def lock_to_invite(db, *, organisation_id, form_id, emailed_before, limit):
        return [
            a for a in mine(organisation_id, form_id)
            if a.answered_at is None
            and (a.email_queued_at is None or a.email_queued_at < emailed_before or a.email_status == "failed")
        ][:limit]

    monkeypatch.setattr(repo, "lock_to_invite", lock_to_invite)
    monkeypatch.setattr(repo, "lock_by_ids", lambda db, *, organisation_id, form_id, assignment_ids: [
        a for a in mine(organisation_id, form_id) if a.id in assignment_ids])
    monkeypatch.setattr(repo, "by_delivery", lambda db, *, organisation_id, delivery_id: next(
        (a for a in found.values() if a.email_delivery_id == delivery_id and a.organisation_id == organisation_id), None))
    monkeypatch.setattr(repo, "find", lambda db, *, form_id, customer_id: next(
        (a for a in found.values() if a.form_id == form_id and a.customer_id == customer_id), None))
    monkeypatch.setattr(repo, "get", lambda db, i: found.get(i))
    monkeypatch.setattr(customers_repo, "get", lambda db, i: people.get(i))
    return found


@pytest.fixture(autouse=True)
def email_on(monkeypatch):
    monkeypatch.setenv("EMAIL_PROVIDERS", "log")


def deliveries(db):
    return [o for o in db.added if isinstance(o, NotificationDelivery)]


# ── queueing ────────────────────────────────────────────────────────────────

def test_everyone_who_has_not_answered_is_emailed_their_own_link(client, db, rows, form):
    rows[303].answered_at = datetime(2026, 11, 2, tzinfo=timezone.utc)
    res = client.post(URL, headers=ADMIN, json={"message": "  We value\nyour visit. "})
    assert res.status_code == 202, res.text
    assert res.json() == {"queued": 2, "already_answered": 0, "recently_emailed": 0, "no_phone": 0, "more": False}
    sent = deliveries(db)
    assert [d.address for d in sent] == ["c1@acme.io", "c2@acme.io"]
    for d, a in zip(sent, (rows[301], rows[302])):
        assert d.organisation_id == 10 and d.recipient_id is None and d.template == "form.invitation"
        token = d.link.split("invite=")[1]
        assert behaviour.read_invite(7, token) == (a.id, a.customer_id)
        assert len(d.link) <= 500
        assert a.email_status == "queued" and a.email_delivery_id == d.id and a.email_count == 1
    assert rows[303].email_status is None
    # the audit log keeps how many, never who
    [event] = [o for o in db.added if isinstance(o, AuditEvent) and o.action == "form.invitations_sent"]
    assert event.data == {"customers": 2} and "c1@" not in str(event.data)


def test_the_email_names_the_form_and_the_organisation_in_the_chosen_language(client, db, rows):
    rows[301].due_at = datetime(2026, 12, 24, 9, tzinfo=timezone.utc)
    client.post(URL, headers=ADMIN, json={"assignment_ids": [301], "locale": "ar", "message": "<b>hi</b>"})
    [row] = deliveries(db)
    assert row.locale == "ar" and row.template == "form.invitation_due"
    message = notifications.message_for(row)
    # one line: a line break in a form's name can't start another header
    assert message.subject == "Acme: Branch visit"
    assert 'dir="rtl"' in message.html and "2026-12-24" in message.text
    assert "&lt;b&gt;hi&lt;/b&gt;" in message.html and "<b>hi</b>" not in message.html
    assert "/public/form/tok?invite=" in message.text and message.text.count("http") == 1


def test_an_email_without_a_note_has_no_gap(client, db, rows):
    client.post(URL, headers=ADMIN, json={"assignment_ids": [301], "message": "   "})
    text = notifications.message_for(deliveries(db)[0]).text
    assert "Hello C1,\n\nAcme would like your answers to Branch visit." in text


def test_nobody_is_emailed_twice_in_a_day_unless_it_failed(client, db, rows):
    now = datetime.now(timezone.utc)
    rows[301].email_queued_at, rows[301].email_status = now - timedelta(hours=2), "sent"
    rows[302].email_queued_at, rows[302].email_status = now - timedelta(hours=2), "failed"
    rows[303].answered_at = now
    res = client.post(URL, headers=ADMIN, json={"assignment_ids": [301, 302, 303]})
    assert res.json() == {"queued": 1, "already_answered": 1, "recently_emailed": 1, "no_phone": 0, "more": False}
    assert [d.address for d in deliveries(db)] == ["c2@acme.io"]
    # a day later they can be reminded
    rows[301].email_queued_at = now - timedelta(hours=25)
    client.post(URL, headers=ADMIN, json={"assignment_ids": [301]})
    assert [d.address for d in deliveries(db)][-1] == "c1@acme.io"


def test_more_than_one_call_sends_is_said(client, db, rows, monkeypatch):
    monkeypatch.setattr(service, "MAX_INVITATIONS_PER_CALL", 2)
    body = client.post(URL, headers=ADMIN, json={}).json()
    assert body["queued"] == 2 and body["more"] is True
    body = client.post(URL, headers=ADMIN, json={}).json()
    assert body["queued"] == 1 and body["more"] is False


# ── who may, and when ───────────────────────────────────────────────────────

def test_another_organisation_can_neither_see_nor_send(client, db, rows):
    res = client.post(URL, headers=OTHER_ORG, json={})
    assert res.status_code == 404 and res.json()["error"] == "forms.not_found"
    assert deliveries(db) == []


def test_an_assignment_of_another_form_or_organisation_is_missing(client, db, rows):
    rows[302].organisation_id = 20
    rows[303].form_id = 8
    for other in (302, 303, 999):
        res = client.post(URL, headers=ADMIN, json={"assignment_ids": [301, other]})
        assert res.status_code == 404 and res.json()["error"] == "customer_assignments.not_found"
    assert deliveries(db) == []


def test_sending_needs_the_permission_and_the_form(client, db, rows):
    assert client.post(URL, headers=employee_token(id=1, permissions=["forms:read"]), json={}).status_code == 403
    agent = employee_token(id=33, permissions=["customers:read", "forms:read"])
    res = client.post(URL, headers=agent, json={})
    assert res.status_code == 403 and res.json()["error"] == "forms.manage_denied"
    assert deliveries(db) == []


@pytest.mark.parametrize("change, code", [
    ({"settings": {"anonymous": True}}, "customer_assignments.anonymous_form"),
    ({"public_token": None}, "customer_assignments.no_public_link"),
    ({"is_active": False}, "customer_assignments.form_closed"),
    ({"is_archived": True}, "customer_assignments.form_closed"),
    ({"settings": {"closes_at": "2020-01-01T00:00:00Z"}}, "customer_assignments.form_closed"),
])
def test_only_an_open_named_public_form_sends_invitations(client, db, rows, form, change, code):
    for k, v in change.items():
        setattr(form, k, v)
    res = client.post(URL, headers=ADMIN, json={})
    assert res.status_code == 409 and res.json()["error"] == code
    assert deliveries(db) == []


def test_without_an_email_provider_nothing_is_queued(client, db, rows, monkeypatch):
    monkeypatch.setenv("EMAIL_PROVIDERS", "")
    res = client.post(URL, headers=ADMIN, json={})
    assert res.status_code == 409 and res.json()["error"] == "customer_assignments.email_off"
    assert deliveries(db) == [] and rows[301].email_status is None


@pytest.mark.parametrize("body", [
    {"assignment_ids": []}, {"assignment_ids": list(range(501))}, {"message": "x" * 1001},
    {"locale": "fr"}, {"to": "someone@else.com"},
])
def test_bad_requests_are_refused(client, db, rows, body):
    assert client.post(URL, headers=ADMIN, json=body).status_code == 422
    assert deliveries(db) == []


def test_sending_is_rate_limited(client, rows):
    codes = [client.post(URL, headers=ADMIN, json={"assignment_ids": [301]}).status_code for _ in range(11)]
    assert codes[:10] == [202] * 10 and codes[10] == 429


# ── sent or failed ──────────────────────────────────────────────────────────

def run_worker(db, monkeypatch, outcome):
    due = [d for d in deliveries(db) if d.status == "pending"]
    for d in due:
        d.status, d.attempts = "sending", (d.attempts or 0) + 1
    monkeypatch.setattr(notifications_repo, "claim_due", lambda db, **kw: due)

    def send(message, **kw):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(messaging, "send", send)
    return notifications.deliver_due(db)


def test_a_sent_email_is_recorded_on_the_assignment(client, db, rows, monkeypatch):
    client.post(URL, headers=ADMIN, json={"assignment_ids": [301]})
    assert run_worker(db, monkeypatch, SendResult("log", "m1"))["sent"] == 1
    assert rows[301].email_status == "sent" and rows[301].email_sent_at is not None


def test_a_retry_stays_queued_and_a_refusal_fails(client, db, rows, monkeypatch):
    client.post(URL, headers=ADMIN, json={"assignment_ids": [301]})
    run_worker(db, monkeypatch, MessagingError("down"))
    assert rows[301].email_status == "queued"
    run_worker(db, monkeypatch, MessagingError("no such address", permanent=True))
    assert rows[301].email_status == "failed" and rows[301].email_sent_at is None


def test_only_the_latest_email_counts(db, rows):
    rows[301].email_delivery_id, rows[301].email_status = 77, "queued"
    service.record_email_result(db, NotificationDelivery(id=76, organisation_id=10, status="failed"))
    assert rows[301].email_status == "queued"
    # nor a delivery of another organisation, whatever its id
    service.record_email_result(db, NotificationDelivery(id=77, organisation_id=20, status="failed"))
    assert rows[301].email_status == "queued"


def test_a_listener_that_fails_keeps_the_send(client, db, rows, monkeypatch):
    client.post(URL, headers=ADMIN, json={"assignment_ids": [301]})

    def broken(db, row):
        raise RuntimeError("no")

    monkeypatch.setitem(notifications._listeners, "form.invitation", broken)
    assert run_worker(db, monkeypatch, SendResult("log"))["sent"] == 1
    assert deliveries(db)[0].status == "sent"


# ── opened and answered ─────────────────────────────────────────────────────

def link_token(a):
    return behaviour.invite_token(a.form_id, a.customer_id, a.id)


def test_opening_the_link_is_recorded_once(client, rows):
    token = link_token(rows[301])
    assert client.get(f"/public/forms/tok?invite={token}").json()["invite"]["first_name"] == "C1"
    first = rows[301].opened_at
    assert first is not None and rows[302].opened_at is None
    client.get(f"/public/forms/tok?invite={token}")
    assert rows[301].opened_at == first


def test_a_forged_or_bare_link_opens_nothing(client, rows):
    client.get("/public/forms/tok")
    client.get(f"/public/forms/tok?invite={link_token(rows[301])[:-2]}xx")
    assert all(a.opened_at is None for a in rows.values())


def test_answering_before_the_email_goes_out_cancels_it(client, db, rows, form, monkeypatch):
    monkeypatch.setattr(subs_repo, "count_finalized_attempts", lambda db, **kw: 0)
    cancelled = []
    monkeypatch.setattr(notifications_repo, "skip_pending", lambda db, i: cancelled.append(i) or True)
    client.post(URL, headers=ADMIN, json={"assignment_ids": [301]})
    queued = rows[301].email_delivery_id
    res = client.post("/public/forms/tok/submit", json={"answers": {"101": "A"}, "invite": link_token(rows[301])})
    assert res.status_code == 201, res.text
    assert rows[301].answered_at is not None
    assert cancelled == [queued] and rows[301].email_status is None and rows[301].email_count == 0


def test_removing_an_assignment_cancels_its_email(client, db, rows, monkeypatch):
    cancelled = []
    monkeypatch.setattr(notifications_repo, "skip_pending", lambda db, i: cancelled.append(i) or True)
    client.post(URL, headers=ADMIN, json={"assignment_ids": [301]})
    assert client.delete("/forms/7/customer-assignments/301", headers=ADMIN).status_code == 204
    assert cancelled == [rows[301].email_delivery_id]


def test_the_list_shows_how_far_each_invitation_got(client, rows, monkeypatch):
    rows[301].email_status, rows[301].email_count = "sent", 2
    rows[301].email_sent_at = rows[301].opened_at = datetime(2026, 11, 3, tzinfo=timezone.utc)
    monkeypatch.setattr(repo, "list_for_form", lambda db, **kw: (list(rows.values()), 3))
    items = client.get("/forms/7/customer-assignments", headers=ADMIN).json()["items"]
    assert items[0]["email_status"] == "sent" and items[0]["email_count"] == 2 and items[0]["opened_at"]
    assert items[1]["email_status"] is None and items[1]["opened_at"] is None


def test_on_a_verified_domain_the_emailed_link_uses_it(client, db, rows, monkeypatch):
    # T2.10.17: the organisation's own domain, asked for the caller's organisation
    from modules.custom_domains import service as custom_domains_service

    asked = []
    monkeypatch.setattr(
        custom_domains_service, "public_origin",
        lambda db, organisation_id: asked.append(organisation_id) or "https://forms.acme.io",
    )
    client.post(URL, headers=ADMIN, json={"assignment_ids": [301]})
    [row] = deliveries(db)
    assert asked == [10]
    assert row.link.startswith("https://forms.acme.io/public/form/") and "invite=" in row.link
    # already whole, the app's address isn't put before it
    assert row.link in notifications.message_for(row).text
