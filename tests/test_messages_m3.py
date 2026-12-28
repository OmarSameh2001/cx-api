"""M3 milestone check, C4, C8, E3, E7 and E9: the name of who sent a response
leaves the messages about it, its events go with it, the queues are taken in
turns and stop in time, and testing the channels has a limit."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from common import turns
from common.services import messaging
from common.services.messaging.base import SendResult
from config import ConnectorsEnv, NotificationsEnv
from modules.events import repository as events_repo
from modules.events.model import OutboxEvent
from modules.forms.model import Form
from modules.notifications import repository as repo
from modules.notifications import service
from modules.notifications.model import Notification, NotificationDelivery
from modules.retention import repository as retention_repo
from modules.submissions import receipt
from modules.submissions.model import Submission
from tests.conftest import employee_token, make_form
from tests.rows import rows  # noqa: F401  (a fixture)
from tests.test_rls import render

NOW = datetime(2026, 12, 27, 9, 0, tzinfo=timezone.utc)
ORG, OTHER = 10, 20


# --- C4: the sender's name -------------------------------------------------------------


@pytest.fixture
def responses(rows):  # noqa: F811
    """12 and 123 on a named form, 13 on one that is anonymous now, 14 anonymised, 15 another organisation's."""
    rows.tables(Form, Submission, Notification, NotificationDelivery, OutboxEvent)
    rows.add(Form, *(dict(id=i, organisation_id=org, type="questionnaire", settings=settings) for i, org, settings in (
        (7, ORG, {}), (8, ORG, {"anonymous": True}), (9, OTHER, {}))))
    rows.add(Submission, *(dict(id=i, form_id=form, organisation_id=org, anonymised_at=at) for i, form, org, at in (
        (12, 7, ORG, None), (123, 7, ORG, None), (13, 8, ORG, None), (14, 7, ORG, NOW), (15, 9, OTHER, None))))
    return rows


def _message(id, about=None, *, link=None, template="submission.received", organisation_id=ORG, **params):
    params = {"form": "Leave", "respondent": "Ahmed", **({"submission_id": about} if about else {}), **params}
    return dict(id=id, organisation_id=organisation_id, recipient_id=2, template=template, params=params,
                link=link if link is not None or about is None else f"/submissions/{about}", created_at=NOW)


def _bell(responses, monkeypatch):
    monkeypatch.setattr(repo, "unread_count", lambda db, recipient_id: 0)
    with responses.session() as db:
        page = service.list_mine(db, employee=SimpleNamespace(id=2, organisation_id=ORG), before_id=None, limit=50,
                                 unread_only=False, locale="en")
    return {n.id: n for n in page.items}


def test_the_bell_names_the_sender_only_while_the_form_does(responses, monkeypatch):
    responses.add(
        Notification, _message(1, 12), _message(2, 13), _message(3, 14),
        # made before the message had the response's id
        _message(4, link="/submissions/123"), _message(5, link="/submissions/13"),
        _message(6, 999),  # gone
        _message(7, 15),  # another organisation's: never taken for one of ours
        _message(8, link="/submissions/12/other"), _message(9),
        _message(10, 13, template="submission.review_assigned"),
    )
    found = _bell(responses, monkeypatch)
    named = {i for i, n in found.items() if "Ahmed" in n.title + n.body}
    assert named == {1, 4}
    for i in (2, 3, 5, 6, 7, 8, 9):
        assert found[i].template == "submission.received_anonymous", i
    assert found[10].template == "submission.review_assigned" and found[2].link == "/submissions/13"


def test_a_page_of_the_bell_asks_once_about_its_responses(monkeypatch, db):
    asked = []
    monkeypatch.setattr(repo, "responses_that_name_their_sender", lambda db, **kw: asked.append(kw) or {12})
    monkeypatch.setattr(repo, "unread_count", lambda db, recipient_id: 0)
    listed = [Notification(**{**_message(i, about), "read_at": None}) for i, about in ((1, 12), (2, 13), (3, 12))]
    monkeypatch.setattr(repo, "list_for", lambda db, **kw: listed)
    me = SimpleNamespace(id=2, organisation_id=ORG)
    kw = dict(employee=me, before_id=None, limit=20, unread_only=False, locale="en")
    assert ["Ahmed" in n.body for n in service.list_mine(db, **kw).items] == [True, False, True]
    assert asked == [{"organisation_id": ORG, "submission_ids": [12, 13]}]
    listed[:] = [Notification(**_message(1, 12, template="workflow.task"))]
    service.list_mine(db, **kw)
    assert len(asked) == 1  # nothing to ask


@pytest.mark.parametrize("about, named", [(12, True), (13, False)])
def test_a_message_still_to_send_does_not_name_them_either(responses, about, named):
    """The form was made anonymous between the answer and a retry."""
    responses.add(NotificationDelivery, {**_message(1, about), "channel": "email", "address": "a@b.co", "locale": "ar"})
    with responses.session() as db:
        message = service.message_for(db.get(NotificationDelivery, 1))
    assert ("Ahmed" in message.text + message.html + message.subject) is named


def test_removing_a_response_removes_the_messages_that_name_its_sender(responses):
    held = [
        _message(1, 12), _message(2, 123), _message(3, link="/submissions/12"), _message(4, link="/submissions/123"),
        _message(5, link="/submissions/12", organisation_id=OTHER), _message(6, 12, organisation_id=OTHER),
        _message(7, link="/submissions/12", template="submission.review_assigned"),
        _message(8, 12, link="", template="form.receipt", answers="Why: Zanzibar"),
    ]
    responses.add(Notification, *held)
    responses.add(NotificationDelivery, *({**m, "channel": "email", "address": "a@b.co", "locale": "en"} for m in held))
    with responses.session() as db:
        retention_repo.delete_workflow_messages(db, organisation_id=ORG, submission_ids=[12])
        db.commit()
    for model in (Notification, NotificationDelivery):
        assert [i for i, in responses.all(model, model.id)] == [2, 4, 5, 6, 7]


def test_the_copy_of_the_answers_says_which_response_it_is_of(db, monkeypatch):
    monkeypatch.setattr(receipt.notifications, "channel_enabled", lambda channel: True)
    monkeypatch.setattr(receipt.notifications_repository, "count_recent_to", lambda db, **kw: 0)
    form = make_form(type="questionnaire", settings={"email_receipt": True})
    assert receipt.queue(db, live=form, answered=form, answers={"101": "A"}, email="a@b.io", name="A", submission_id=12)
    assert db.added[0].params["submission_id"] == 12
    assert "12" not in service.message_for(db.added[0]).text


# --- C8: the events ------------------------------------------------------------------------


def _event(id, about, status, **values):
    return dict(id=id, event_type="submission.submitted", aggregate_type="submission", aggregate_id=about,
                organisation_id=ORG, payload={"user_id": 2}, status=status, available_at=NOW, **values)


def test_the_events_of_a_removed_response_go_once_they_are_over(responses):
    responses.add(
        OutboxEvent, _event(1, 999, "done"), _event(2, 999, "failed"), _event(3, 14, "failed"), _event(4, 14, "done"),
        _event(5, 999, "pending"), _event(6, 14, "pending"),  # still to run
        _event(7, 12, "done"), _event(8, 12, "failed"),  # kept, to be replayed
        {**_event(9, 999, "failed"), "aggregate_type": "form"}, _event(10, 15, "failed"),
    )
    with responses.session() as db:
        assert retention_repo.delete_events_of_removed_responses(db) == 4
        db.commit()
    assert [i for i, in responses.all(OutboxEvent, OutboxEvent.id)] == [5, 6, 7, 8, 9, 10]


# --- E7: the organisations take turns -------------------------------------------------------


@pytest.fixture
def queues(rows):  # noqa: F811
    rows.tables(OutboxEvent, NotificationDelivery)
    return rows


def _delivery(id, organisation_id, minutes, **values):
    return dict(**{"id": id, "organisation_id": organisation_id, "channel": "email", "address": "a@b.co",
                   "template": "task.assigned", "params": {}, "locale": "en", "status": "pending", "attempts": 0,
                   "next_attempt_at": NOW - timedelta(minutes=minutes), "created_at": NOW, **values})


def test_one_busy_organisation_does_not_hold_up_the_others(queues):
    def events(organisation_id, ids, minutes):
        return [{**_event(i, 5, "pending"), "organisation_id": organisation_id,
                 "available_at": NOW - timedelta(minutes=minutes) + timedelta(milliseconds=i)} for i in ids]

    queues.add(
        OutboxEvent, *events(ORG, range(1, 201), 60), *events(OTHER, (301, 302), 5), *events(30, (401,), 1),
        *events(None, (501,), 2),  # about no organisation
        *events(40, (601,), -10),  # not due
        {**_event(701, 5, "done"), "organisation_id": 50},
    )
    with queues.session() as db:
        taken = events_repo.pending_event_ids(db, now=NOW, limit=10)
        assert taken == [1, 301, 501, 401, 2, 302, 3, 4, 5, 6]
        # with no room for all of them, the longest waiting first
        assert events_repo.pending_event_ids(db, now=NOW, limit=2) == [1, 301]
        everything = events_repo.pending_event_ids(db, now=NOW, limit=1000)
    # each one's own order is as it was
    assert [i for i in everything if i <= 200] == list(range(1, 201)) and len(everything) == 204


def test_nothing_due_asks_for_nothing(queues):
    with queues.session() as db:
        assert events_repo.pending_event_ids(db, now=NOW, limit=10) == []
        assert repo.claim_due(db, now=NOW, limit=10, hold=timedelta(minutes=10)) == []


def test_it_looks_at_no_more_than_the_limit_of_each_organisation():
    """On Postgres: from one organisation to the next in the index, then the
    first rows of each, never the backlog."""
    sent = []

    class Db:
        def execute(self, stmt):
            sent.append(" ".join(str(stmt.compile(dialect=postgresql.dialect())).split()))
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [ORG, OTHER]))

    turns.due_ids(Db(), OutboxEvent, OutboxEvent.available_at, events_repo._due(NOW), limit=7)
    organisations, taken = sent
    assert organisations.startswith("WITH RECURSIVE waiting(id) AS (SELECT min(event_outbox.organisation_id)")
    assert "event_outbox.organisation_id > waiting.id" in organisations and "GROUP BY" not in organisations
    # both, and what belongs to none, each with a limit of its own; then the whole
    assert taken.count("ORDER BY event_outbox.available_at, event_outbox.id LIMIT") == 3 and taken.count("LIMIT") == 4
    assert "event_outbox.organisation_id IS NULL" in taken


def test_messages_take_turns_too_and_are_claimed(queues):
    queues.add(NotificationDelivery, *(_delivery(i, ORG, 60 - i) for i in range(1, 6)), _delivery(9, OTHER, 1),
               _delivery(10, OTHER, -5), _delivery(11, OTHER, 3, status="sent"),
               _delivery(12, 30, 2, status="sending", attempts=1))  # its worker died
    with queues.session() as db:
        claimed = repo.claim_due(db, now=NOW, limit=4, hold=timedelta(minutes=10))
        assert [r.id for r in claimed] == [1, 12, 9, 2]
        assert {r.status for r in claimed} == {"sending"} and [r.attempts for r in claimed] == [1, 2, 1, 1]
        db.commit()
        # held: the next worker gets the others
        assert [r.id for r in repo.claim_due(db, now=NOW, limit=9, hold=timedelta(minutes=10))] == [3, 4, 5]


@pytest.fixture
def sending(queues, monkeypatch):
    """Sends take a second each on this clock. `sent` are their ids."""
    clock = SimpleNamespace(at=0.0, sent=[], during=lambda: None)

    def send(message):
        clock.at += 1
        clock.sent.append(int(message.reference.removeprefix("delivery-")))
        clock.during()
        return SendResult("log")

    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: clock.at))
    monkeypatch.setattr(messaging, "send", send)
    monkeypatch.setattr(service, "_now", lambda: NOW)
    monkeypatch.setattr(NotificationsEnv, "NOTIFICATIONS_DELIVER_MAX_SECONDS", 2.5)
    return clock


def _state(queues):
    d = NotificationDelivery
    return queues.all(d, d.id, d.status, d.attempts, d.next_attempt_at)


def test_a_run_out_of_time_leaves_the_rest_for_the_next(queues, sending):
    before = [_delivery(i, ORG, 60 - i, attempts=1 if i == 5 else 0) for i in range(1, 6)]
    queues.add(NotificationDelivery, *before)
    with queues.session() as db:
        assert service.deliver_due(db) == {"sent": 3, "failed": 0, "retrying": 0}
    assert [(status, attempts) for _, status, attempts, _ in _state(queues)] == [
        ("sent", 1), ("sent", 1), ("sent", 1), ("pending", 0), ("pending", 1),
    ]
    # in the place they had
    assert [at.replace(tzinfo=timezone.utc) for *_, at in _state(queues)[3:]] == [m["next_attempt_at"] for m in before[3:]]
    with queues.session() as db:
        assert service.deliver_due(db)["sent"] == 2
    assert sending.sent == [1, 2, 3, 4, 5]


def test_what_another_worker_took_meanwhile_is_not_given_back(queues, sending):
    queues.add(NotificationDelivery, *(_delivery(i, ORG, 60 - i) for i in range(1, 5)))

    def taken():
        if len(sending.sent) == 3:  # this run stalled for longer than its hold
            with queues.engine.begin() as connection:
                connection.exec_driver_sql(
                    "UPDATE notification_deliveries SET attempts = 2, next_attempt_at = '2026-12-27 09:30:00.000000' WHERE id = 4"
                )

    sending.during = taken
    with queues.session() as db:
        service.deliver_due(db)
    assert _state(queues)[3][1:3] == ("sending", 2)


# --- E9: testing the channels -----------------------------------------------------------------


def test_testing_the_channels_has_a_limit_per_person(client, monkeypatch):
    monkeypatch.setattr(ConnectorsEnv, "CONNECTORS_TESTS_PER_MINUTE", 2)
    monkeypatch.setattr(service, "notify", lambda db, **kw: ([1], []))

    def test(id):
        return client.post("/notifications/test", json={"channels": ["in_app"]}, headers=employee_token(id=id, is_admin=True))

    assert [test(2).status_code for _ in range(3)] == [200, 200, 429]
    assert test(3).status_code == 200


def test_a_channel_is_tested_once_per_request(client):
    res = client.post("/notifications/test", json={"channels": ["sms", "email", "sms"]},
                      headers={**employee_token(id=2, is_admin=True), "Accept-Language": "ar"})
    assert res.status_code == 422 and "يمكن اختبار كل قناة مرة واحدة في الطلب" in res.text


# --- the migration (E3, and the queues' indexes) ----------------------------------------------


BEFORE, AFTER = "5c6d7e8f9a0b", "6d7e8f9a0b1c"


def _roles(engine):
    """Role and permission rows as the migration finds them."""
    with engine.begin() as c:
        c.exec_driver_sql("CREATE TABLE roles (id, name, is_system)")
        c.exec_driver_sql("CREATE TABLE permissions (id, resource, action)")
        c.exec_driver_sql("CREATE TABLE role_permissions (role_id, permission_id, updated_by, updated_at)")
        c.exec_driver_sql("INSERT INTO permissions VALUES (1, 'submissions', 'read'), (2, 'dashboards', 'read'), (3, 'dashboards', 'update')")
        c.exec_driver_sql(
            "INSERT INTO roles VALUES (1, 'admin', 1), (2, 'manager', 0), (3, 'manager', 0), (4, 'manager', 0), "
            "(5, 'manager', 0), (6, 'Branch manager', 0), (7, 'agent', 0), (8, 'manager', 1)"
        )
        # 3 has it from whoever manages the roles, 4 since it was made, 5 can't read responses any more
        c.exec_driver_sql(
            "INSERT INTO role_permissions VALUES (2, 1, NULL, 'x'), (3, 1, 9, 'x'), (3, 2, 9, 'x'), (4, 1, NULL, 'x'), "
            "(4, 2, NULL, 'x'), (6, 1, 9, 'x'), (7, 1, 9, 'x'), (8, 1, NULL, 'x')"
        )


def _run(engine, sql, start):
    [statement] = [s for s in sql.split(";\n") if s.strip().startswith(start)]
    with engine.begin() as c:
        c.exec_driver_sql(statement.replace("TIMESTAMPTZ ", ""))
        return [r[0] for r in c.exec_driver_sql("SELECT role_id FROM role_permissions WHERE permission_id = 2 ORDER BY 1")]


def test_the_migration_gives_managers_their_dashboards(rows):  # noqa: F811
    _roles(rows.engine)
    upgrade, downgrade = render("upgrade", BEFORE, AFTER), render("downgrade", AFTER, BEFORE)
    for _ in range(2):  # again changes nothing
        assert _run(rows.engine, upgrade, "INSERT INTO role_permissions") == [2, 3, 4]
    assert _run(rows.engine, downgrade, "DELETE FROM role_permissions") == [3, 4]


def test_the_migration_waits_for_no_lock_and_makes_the_queues_indexes():
    upgrade, downgrade = render("upgrade", BEFORE, AFTER), render("downgrade", AFTER, BEFORE)
    for sql in (upgrade, downgrade):
        assert "SET LOCAL lock_timeout = '500ms'" in sql and "SET LOCAL idle_in_transaction_session_timeout = '5s'" in sql
    for model, name, when, status in (
        (OutboxEvent, "ix_event_outbox_turns", "available_at", "status = 'pending'"),
        (NotificationDelivery, "ix_notification_deliveries_turns", "next_attempt_at", "status IN ('pending', 'sending')"),
    ):
        assert f"CREATE INDEX {name} ON {model.__tablename__} (organisation_id, {when}, id) WHERE {status}" in upgrade
        assert f"DROP INDEX {name}" in downgrade
        [index] = [i for i in model.__table__.indexes if i.name == name]
        assert [c.name for c in index.columns] == ["organisation_id", when, "id"]
