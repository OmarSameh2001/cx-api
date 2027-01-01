"""E4.1: a form whose responses a form step ties to others' isn't made
anonymous, and a run whose response is anonymous now makes no such tie.
Saving a form and the steps run for real, on workflow_world.py."""

import pytest
from sqlalchemy.dialects import postgresql

from modules.forms import repository as forms_repo
from modules.forms import service as forms_service
from modules.workflow_tasks import repository as tasks_repo
from modules.workflows import approvals
from tests.test_form_steps_e41 import answer, begin, begun, desk, retain, send, steps  # noqa: F401  (desk is a fixture)
from tests.test_workflow_tasks_e35 import (
    approval, asks, make_anonymous, office, person, refused, signed, someone, tasks,  # noqa: F401
)
from tests.workflow_world import ORG, OTHER, document, node, world  # noqa: F401  (a fixture)

ANONYMOUS = {"settings": {"anonymous": True}}
DAY = {"amount": 1, "unit": "days"}


@pytest.fixture
def maker(desk, monkeypatch):  # noqa: F811
    """The desk with 9, who made both forms and saves them."""
    person(desk, 9)
    with desk.engine.begin() as connection:
        connection.exec_driver_sql("ALTER TABLE submissions ADD COLUMN anonymised_at DATETIME")

    def update_form(db, form, *, data, fields, before_commit):
        for name, value in data.items():
            setattr(form, name, value)
        return form

    monkeypatch.setattr(forms_repo, "update_form", update_form)
    return desk


def save(world, form_id, body=ANONYMOUS):  # noqa: F811
    return world.client.patch(
        f"/forms/{form_id}", json=body, headers=signed(world, 9, "forms:read", "forms:update"))


def saved(answer):
    assert answer.status_code == 200, answer.text
    return answer.json()["settings"]


def tied(answer):
    assert (answer.status_code, answer.json()["error"]) == (409, "forms.anonymous_after_form_step"), answer.text


def forget(world, id):  # noqa: F811
    """What retention does to a response: the ties, and its mark."""
    retain(world, id)
    with world.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE submissions SET anonymised_at = '2026-12-24' WHERE id = ?", (id,))


# --- making a form anonymous ---


def test_not_while_a_workflow_about_it_asked_for_a_form(maker):
    assert saved(save(maker, 7))["anonymous"] is True  # nothing ties it yet
    maker.form.settings = {}
    begin(maker)
    tied(save(maker, 7))
    assert not (maker.form.settings or {}).get("anonymous")


def test_nor_while_a_response_of_it_answers_a_form_step(maker):
    task = begin(maker)
    assert saved(save(maker, 8))["anonymous"] is True  # asked for, and not answered
    maker.other.settings = {}
    id = begun(maker, 3, task)
    tied(save(maker, 8))
    send(maker, id)
    maker.run()
    tied(save(maker, 8))
    tied(save(maker, 7))


def test_an_approval_ties_nothing(maker):
    maker.publish(asks(approval(someone(3))))
    maker.event()
    maker.run()
    assert len(tasks(maker)) == 1 and saved(save(maker, 7))["anonymous"] is True


def test_its_other_settings_still_save(maker):
    begun(maker, 3, begin(maker))
    for form_id in (7, 8):
        shown = saved(save(maker, form_id, {"settings": {"anonymous": False, "edit_window_minutes": 5}}))
        assert (shown["anonymous"], shown["edit_window_minutes"]) == (False, 5)
    # one that was anonymous already is no change, and can be named again
    maker.form.settings = {"anonymous": True}
    assert saved(save(maker, 7, {"settings": {"anonymous": True, "edit_window_minutes": 9}}))["anonymous"] is True
    assert saved(save(maker, 7, {"settings": {"anonymous": False}}))["anonymous"] is False


@pytest.mark.parametrize("form_id, response", [(7, 500), (8, 800)])
def test_once_retention_has_parted_them_it_may(maker, form_id, response):
    send(maker, begun(maker, 3, begin(maker)))
    maker.run()
    tied(save(maker, form_id))
    forget(maker, response)
    assert saved(save(maker, form_id))["anonymous"] is True


def test_by_its_type_too(maker, monkeypatch):
    """Only a questionnaire is anonymous, and a draft may change its type."""
    maker.form.type, maker.form.settings, maker.form.current_version_id = "exam", {"anonymous": True}, None
    monkeypatch.setattr(tasks_repo, "is_tied_by_form_step", lambda db, form_id, organisation_id: True)
    tied(save(maker, 7, {"type": "questionnaire"}))


def test_no_version_holds_the_setting(maker):
    """So neither publishing, activating nor restoring one brings it."""
    maker.form.settings = {"anonymous": True}
    assert "settings" not in forms_service.snapshot_of(maker.form)


def test_a_copy_may_be_anonymous(maker):
    """It is another form, with no responses: what the message says to do."""
    begin(maker)
    with maker.engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO forms (id, name, type, settings) VALUES (9, 'Copy', 'questionnaire', '{}')")
    import db as database
    with database.organisation_session(ORG) as db:
        assert tasks_repo.is_tied_by_form_step(db, 7, ORG) and not tasks_repo.is_tied_by_form_step(db, 9, ORG)
        assert not tasks_repo.is_tied_by_form_step(db, 7, OTHER)


# --- at the same moment ---


class Asked:
    def __init__(self):
        self.sql = []

    def scalar(self, stmt):
        self.sql.append(" ".join(str(
            stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})).split()))

    def execute(self, stmt):
        self.scalar(stmt)
        return self

    def all(self):
        return []


def test_both_queries_keep_to_the_organisation():
    db = Asked()
    assert tasks_repo.is_tied_by_form_step(db, 7, ORG) is False
    assert len(db.sql) == 2
    for sql in db.sql:
        assert "workflow_tasks.organisation_id = 10" in sql and "submissions.organisation_id = 10" in sql


def test_a_step_holds_the_forms_that_a_save_locks():
    db = Asked()
    forms_repo.hold_forms(db, {8, 7}, ORG)
    [sql] = db.sql
    assert "forms.id IN (7, 8) AND forms.organisation_id = 10 ORDER BY forms.id FOR SHARE" in sql


def test_the_save_looks_with_the_form_locked(maker, monkeypatch):
    order = []
    monkeypatch.setattr(forms_repo, "lock_form", lambda db, id: order.append("lock"))
    monkeypatch.setattr(tasks_repo, "is_tied_by_form_step", lambda *a: order.append("look") or False)
    saved(save(maker, 7))
    assert order == ["lock", "look"]


def test_the_step_holds_them_before_it_asks_and_before_it_is_answered(maker, monkeypatch):
    held, real = [], forms_repo.hold_forms
    monkeypatch.setattr(forms_repo, "hold_forms", lambda db, ids, organisation_id: (
        held.append((set(ids), len(tasks(maker)), organisation_id)), real(db, ids, organisation_id))[1])
    task = begin(maker)
    assert held == [({7, 8}, 0, ORG)]
    begun(maker, 3, task)
    assert held[1:] == [({7, 8}, 1, ORG)]


def test_what_a_step_reads_is_what_it_holds(maker, monkeypatch):
    """A save that came first is seen, whatever was loaded before the lock."""
    task = begin(maker)
    for form_id in (7, 8):
        now = {7: maker.form, 8: maker.other}
        rows = {i: type("Row", (), {"type": "questionnaire", "settings": {"anonymous": i == form_id}}) for i in now}
        monkeypatch.setattr(forms_repo, "hold_forms", lambda db, ids, organisation_id: rows)
        refused(answer(maker, 3, task), 409, "form_anonymous")
    assert tasks(maker)[0].answer_submission_id is None


# --- a run whose response is anonymous now ---


def later(world, step, *more):  # noqa: F811
    """Sent by name; made anonymous while the run waits; then it comes to this step."""
    links = [("t", "next", "w"), ("w", "next", step["id"])]
    ports = ("approved", "rejected") if step["type"] == "approval" else ("next",)
    world.publish(document(node("w", "wait", duration=DAY), step, node("d", "end"),
                           links=[*links, *((step["id"], p, "d") for p in ports)]))
    world.event()
    world.run()
    make_anonymous(world)
    world.later(days=1)
    world.run()
    return world.instance


def test_a_form_step_stops_it(maker):
    one = later(maker, node("fill", "form", form_id=8, assignee=someone(3)))
    assert one.requester_id == 2
    assert (one.status, one.error, tasks(maker)) == ("failed", "form_anonymous", [])


@pytest.mark.parametrize("step", [approval(someone(3)), node("ask", "task", assignees=[someone(3)])])
def test_an_approval_or_a_task_goes_on(maker, step):
    assert later(maker, step).status == "waiting" and [t.assignee_id for t in tasks(maker)] == [3]


def test_one_that_never_knew_who_sent_it_may_ask(maker):
    maker.submission.user_id, maker.submission.employee = None, None
    make_anonymous(maker)
    assert begun(maker, 3, begin(maker)) == 800 and maker.instance.requester_id is None


def test_nor_is_one_asked_before_answered(maker):
    task = begin(maker)
    make_anonymous(maker)
    refused(answer(maker, 3, task), 409, "form_anonymous")
    assert tasks(maker)[0].answer_submission_id is None and 800 not in maker.submissions


def test_a_response_that_is_gone_is_taken_for_anonymous(maker):
    given = {"form_id": 8, "about_form_id": None, "organisation_id": ORG}
    assert not approvals.can_ask_by_name(None, requester_id=2, **given)
    assert approvals.can_ask_by_name(None, requester_id=None, **given)
