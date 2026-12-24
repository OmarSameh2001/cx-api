"""E3.4: what a workflow does by itself (modules/workflows/actions.py) and
who its people rules mean (people.py)."""

from types import SimpleNamespace

import pytest
from pydantic import TypeAdapter

import db as database
from modules.audit.model import AuditEvent
from modules.notifications import service as notifications
from modules.notifications import templates
from modules.submissions import repository as subs_repo
from modules.workflows import actions, people
from modules.workflows.document import PersonRule
from modules.workflows.steps import StepFailed
from tests.workflow_world import ORG, SECRET, node, straight, tell, world  # noqa: F401  (a fixture)


def set_status(status):
    return node("act", "action", run={"action": "submission.set_review_status", "status": status})


def run_action(world, status, decisions=None):
    world.publish(straight(set_status(status)))
    world.event()
    if decisions is not None:
        world.change(decisions=decisions)
    world.run()
    return world.instance


# --- the review status ---


@pytest.mark.parametrize("now, wanted, allowed", [
    (None, "in_review", True), (None, "approved", True), (None, "rejected", True),
    ("in_review", "approved", True), ("in_review", "rejected", True),
    ("approved", "in_review", True), ("rejected", "in_review", True),
    ("approved", "rejected", False), ("rejected", "approved", False),
])
def test_the_moves_a_workflow_may_make(world, now, wanted, allowed):
    world.submission.review_status = now
    one = run_action(world, wanted)
    assert world.submission.review_status == (wanted if allowed else now)
    assert (one.status, one.error) == (("completed", None) if allowed else ("failed", "review_move"))
    assert world.emitted == (["submission.status_changed"] if allowed else [])


def test_the_status_it_already_has_changes_nothing(world):
    world.submission.review_status, world.submission.reviewed_by = "approved", 9
    assert run_action(world, "approved").status == "completed"
    assert world.submission.reviewed_by == 9 and world.emitted == []
    assert world.log("workflow.step")[0].data["changed"] is False
    assert [e for e in world.rows(AuditEvent) if e.action == "submission.review_changed"] == []


def test_no_person_is_named_and_nothing_is_committed(world, monkeypatch):
    monkeypatch.setattr(subs_repo, "save", lambda db, s: pytest.fail("save commits"))
    run_action(world, "approved")
    assert world.submission.reviewed_by is None and world.submission.reviewed_at is not None
    [entry] = [e for e in world.rows(AuditEvent) if e.action == "submission.review_changed"]
    assert (entry.actor_id, entry.ip, entry.organisation_id, entry.entity_id) == (None, None, ORG, 500)
    assert entry.changes == {"status": [None, "approved"]}
    assert entry.data == {"form_id": 7, "workflow_instance_id": 1}


@pytest.mark.parametrize("decisions, reason", [
    ({}, None),
    ({"a": {"outcome": "approved", "comment": "fine", "at": "2026-12-24T12:00:00Z"}}, None),
    ({"a": {"outcome": "rejected", "at": "2026-12-24T12:00:00Z"}}, None),
    # the last by time, not by where it is in the document
    ({"b": {"outcome": "rejected", "comment": SECRET, "at": "2026-12-24T12:00:00Z"},
      "a": {"outcome": "rejected", "comment": "too long", "at": "2026-12-24T09:00:00Z"}}, SECRET),
])
def test_a_rejection_gives_the_last_rejecting_comment(world, decisions, reason):
    run_action(world, "rejected", decisions)
    assert world.submission.review_status == "rejected" and world.submission.review_reason == reason
    assert SECRET not in str([e.data for e in world.rows(AuditEvent)])


def test_a_response_that_is_not_finished_is_refused(world):
    world.publish(straight(set_status("approved")))
    world.event()
    world.submission.status = "in_progress"
    world.run()
    assert world.instance.error == "submission_not_finalized"


def test_a_new_action_needs_no_change_to_the_engine(world):
    @actions.action("demo.count")
    def count(step, config):
        return {"instance": step.instance.id, "times": config.times}

    try:
        assert actions.run(SimpleNamespace(instance=SimpleNamespace(id=3)), SimpleNamespace(action="demo.count", times=2)) \
            == {"action": "demo.count", "instance": 3, "times": 2}
    finally:
        del actions.ACTIONS["demo.count"]
    for config in (None, SimpleNamespace(action="demo.count")):
        with pytest.raises(StepFailed, match="action_unknown"):
            actions.run(None, config)


# --- messages ---


def test_a_message_is_filled_in_from_rules(world, monkeypatch):
    sent = []
    monkeypatch.setattr(notifications, "notify", lambda db, **kw: sent.append(kw) or ([], [1, 2]))
    world.publish(straight(tell(
        {"kind": "requester"}, {"kind": "manager"},
        params={"title": {"var": "q.why"}, "body": {"+": [{"var": "fields.days"}, 1]}}, channels=["in_app", "email"],
    )))
    world.event()
    world.run()
    assert sent == [{
        "organisation_id": ORG, "recipient_ids": [2, 3], "template": "system.message",
        "params": {"title": SECRET, "body": "6", "submission_id": 500}, "channels": ["in_app", "email"],
    }]
    data = world.log("workflow.step")[0].data
    assert (data["recipients"], data["in_app"], data["deliveries"]) == (2, 0, 2)


def test_a_message_says_which_response_it_is_about_whatever_its_parameters_are_called(world):
    world.publish(straight(tell(params={"title": "Leave", "body": "Hi", "submission_id": "999"})))
    world.event()
    world.run()
    [message] = world.told
    assert message.params["submission_id"] == 500  # what retention looks for
    for locale in templates.LOCALES:
        assert templates.render(message.template, message.params, locale) == templates.Text("Leave", "Hi")


def test_no_template_shows_the_responses_id():
    for name, texts in templates.TEMPLATES.items():
        assert not any("{submission_id}" in text.title + text.body for text in texts.values()), name


def test_with_nobody_to_tell_the_workflow_goes_on(world):
    world.people[2].is_active = False
    world.publish(straight(tell()))
    world.event()
    world.run()
    assert world.instance.status == "completed" and world.told == []
    assert world.log("workflow.step")[0].data["recipients"] == 0


def test_a_workflow_cannot_send_the_apps_own_messages(world):
    world.publish(straight(tell(template="system.test")))
    world.event()
    world.run()
    assert world.instance.error == "template_unknown" and world.told == []


@pytest.mark.parametrize("value, text", [
    (None, ""), ("a", "a"), (3, "3"), (3.0, "3"), (2.5, "2.5"), (True, "true"), (["a", 2.0], "a, 2"),
    ({"Clean": "No", "Fast": None}, "Clean: No, Fast: "),
])
def test_a_value_in_a_message(value, text):
    assert actions.as_text(value) == text


# --- people ---

ABOUT = {"requester": {"id": 2, "unit": 40, "role": 6}, "subject": {"id": 4, "unit": 50}}
NOBODY = {"requester": {"id": None, "unit": None, "role": None}, "subject": {"id": None, "unit": None}}


@pytest.mark.parametrize("rule, found", [
    ({"kind": "requester"}, [2]),
    ({"kind": "manager"}, [3]),
    ({"kind": "manager", "levels": 2}, [4]),
    ({"kind": "manager", "levels": 3}, []),
    ({"kind": "manager", "of": "subject"}, []),  # has none
    ({"kind": "unit_head"}, [3]),
    ({"kind": "unit_head", "of": "subject"}, []),  # deactivated
    ({"kind": "unit_head", "unit_id": 40, "of": "subject"}, [3]),
    ({"kind": "unit_head", "unit_id": 60}, []),  # another organisation's unit
    ({"kind": "role", "role_id": 6}, [2]),
    ({"kind": "role", "role_id": 5, "of": "subject"}, [4]),
    ({"kind": "role", "role_id": 5, "unit_id": 40, "of": "subject"}, [3]),
    ({"kind": "role", "role_id": 6, "unit_id": 50}, []),  # deactivated
    ({"kind": "role", "role_id": 6, "unit_id": 60}, []),  # another organisation's
    ({"kind": "role"}, []),
    ({"kind": "employee", "employee_id": 4}, [4]),
    ({"kind": "employee", "employee_id": 5}, []),  # deactivated
    ({"kind": "employee", "employee_id": 90}, []),  # another organisation's
    ({"kind": "employee"}, []),
])
def test_who_a_rule_means(world, rule, found):
    with database.organisation_session(ORG) as db:
        assert people.resolve(db, TypeAdapter(PersonRule).validate_python(rule), ABOUT, organisation_id=ORG) == found


@pytest.mark.parametrize("kind", ["requester", "manager", "unit_head", "role"])
def test_an_unknown_requester_means_nobody_and_never_everybody(world, kind):
    rule = {"kind": kind, **({"role_id": 6} if kind == "role" else {})}
    with database.organisation_session(ORG) as db:
        assert people.resolve(db, TypeAdapter(PersonRule).validate_python(rule), NOBODY, organisation_id=ORG) == []


def test_several_rules_keep_their_order_and_name_each_person_once(world):
    rules = [{"kind": "employee", "employee_id": 4}, {"kind": "manager"}, {"kind": "unit_head"}, {"kind": "requester"}]
    rules = [TypeAdapter(PersonRule).validate_python(r) for r in rules]
    with database.organisation_session(ORG) as db:
        assert people.resolve_all(db, rules, ABOUT, organisation_id=ORG) == [4, 3, 2]
