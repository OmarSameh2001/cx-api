"""E4.1: what stops a workflow with a wait, a form step or a sub-workflow from
being published (modules/workflows/checks.py)."""

import pytest

from modules.workflows import repository as workflows_repo
from modules.workflows.document import MAX_DEPTH, WorkflowDocument, output_ports
from tests.test_workflow_checks_e33 import (
    FORMS, ORG, a_form, config_of, edge, found, node, queries, started_by_another,  # noqa: F401  (a fixture)
)

ASK = {"kind": "employee", "employee_id": 3}
DAY = {"amount": 1, "unit": "days"}


def line(*steps, trigger=None):
    """trigger -> each step -> an end, with every port of a step leading on."""
    nodes = [node("start", "trigger", **{"form_id": 7, **(trigger or {})}), *steps, node("done", "end")]
    parsed = WorkflowDocument.model_validate({"nodes": nodes}).nodes
    return {"schema": "workflow/1.0", "nodes": nodes, "edges": [
        edge(a.id, b.id, port) for a, b in zip(parsed, parsed[1:]) for port in output_ports(a)
    ]}


@pytest.fixture
def live(monkeypatch):
    """The live workflows, by id."""
    documents = {}
    monkeypatch.setattr(workflows_repo, "live_documents", lambda db, ids, organisation_id: {
        i: documents[i] for i in ids if i in documents and organisation_id == ORG
    })
    return documents


# --- waiting ---


@pytest.mark.parametrize("config, ports", [
    ({"duration": DAY}, ["next"]), ({"until": {"var": "q.start_date"}}, ["next"]),
    ({"event": "submission.reviewed"}, ["next"]),
    ({"event": "submission.reviewed", "duration": DAY}, ["next", "timeout"]),
    ({"event": "submission.reviewed", "until": {"var": "q.start_date"}}, ["next", "timeout"]),
])
def test_a_wait_has_a_way_out_for_its_time_only_next_to_an_event(config, ports):
    doc = line(node("w", "wait", **config))
    assert output_ports(WorkflowDocument.model_validate(doc).nodes[1]) == ports
    assert found(doc) == []


def test_a_wait_for_nothing():
    assert found(line(node("w", "wait"))) == [("wait_missing", "w", None, "config")]


def test_a_wait_for_a_grade_needs_a_scored_form(monkeypatch):
    doc = line(node("w", "wait", event="submission.graded"))
    assert found(doc) == [("wait_never_graded", "w", None, "config.event")]
    monkeypatch.setitem(FORMS, (ORG, 7), a_form(type="exam"))
    assert found(doc) == []
    monkeypatch.setitem(FORMS, (ORG, 7), a_form(snapshot={"fields": [], "scoring": {"enabled": True}}))
    assert found(doc) == []


def test_a_review_the_workflow_holds_never_ends_by_hand():
    wait = node("w", "wait", event="submission.reviewed")
    held = [("wait_review_held", "w", None, "config.event")]
    assert found(line(node("ask", "approval", approvers=[ASK]), wait)) == held
    assert found(line(wait, trigger={"events": []})) == held


# --- forms ---


@pytest.mark.parametrize("live_now, code", [
    ({"settings": {"anonymous": True}}, "form_step_anonymous"),
    ({"submitter_type": ["customer"]}, "form_step_not_employees"),
])
def test_a_form_step_needs_a_form_employees_answer_by_name(monkeypatch, live_now, code):
    doc = line(node("fill", "form", form_id=8, assignee=ASK))
    assert found(doc) == []
    monkeypatch.setitem(FORMS, (ORG, 8), a_form(**live_now))
    assert found(doc) == [(code, "fill", None, "config.form_id")]


def test_its_deadline_is_checked_like_a_task_s():
    doc = line(node("fill", "form", form_id=8, assignee=ASK, deadline={
        "amount": 1, "escalation": {"kind": "notify", "recipients": [{"kind": "role"}]},
    }))
    assert found(doc) == [("role_missing", "fill", None, "config.deadline.escalation.recipients.0.role_id")]


@pytest.mark.parametrize("path, code", [
    ("forms.fill.cover", None), ("forms.fill.grid.1", None), ("decisions.fill.outcome", None),
    ("forms.fill.gone", "rule_unknown_question"), ("forms.fill.grid.2", "rule_unknown_row"),
    ("forms.fill.cover.0", "rule_unknown_row"), ("forms.ask.cover", "rule_unknown_form_step"),
    ("forms.later.cover", "rule_later_decision"), ("forms.fill", "rule_unknown_reference"),
])
def test_later_rules_read_its_answers(monkeypatch, path, code):
    monkeypatch.setitem(FORMS, (ORG, 8), a_form(
        {"id": 1, "key": "cover", "type": "short_text"},
        {"id": 2, "key": "grid", "type": "choice_grid", "config": {"rows": ["May", "June"]}},
    ))
    doc = line(
        node("ask", "task", assignees=[ASK]), node("fill", "form", form_id=8, assignee=ASK),
        node("c", "condition", branches=[{"id": "b", "when": {"!=": [{"var": path}, None]}}]),
        node("later", "form", form_id=8, assignee=ASK),
    )
    assert found(doc) == ([(code, "c", None, "config.branches.0.when")] if code else [])


def test_a_trigger_cannot_read_them():
    doc = line(node("fill", "form", form_id=8, assignee=ASK), trigger={"filter": {"var": "forms.fill.cover"}})
    assert found(doc) == [("rule_too_early", "start", None, "config.filter")]


# --- sub-workflows ---


def child(id, name="sub", **config):
    return node(name, "sub_workflow", workflow_id=id, **config)


def issue(code):
    return [(code, "sub", None, "config.workflow_id")]


def test_it_must_be_made_to_be_started_by_another(live):
    live[5] = started_by_another()
    assert found(line(child(5))) == []
    live[5] = line(trigger={"form_id": 7})
    assert found(line(child(5))) == issue("workflow_has_events")
    live[5] = started_by_another(form_id=7)
    assert found(line(child(5))) == []
    live[5] = started_by_another(form_id=8)
    assert found(line(child(5))) == issue("workflow_other_form")
    assert found(line(child(6))) == issue("workflow_not_found")


def calling(*ids):
    return line(*(child(i, f"to{i}") for i in ids), trigger={"events": [], "form_id": None})


def test_one_that_leads_back_is_refused(live):
    live.update({5: calling(6), 6: calling(99)})
    assert found(line(child(5)), workflow_id=99) == issue("workflow_cycle")
    assert found(line(child(5)), workflow_id=98) == []  # 99 isn't live
    assert found(line(child(5)), workflow_id=None) == []  # a new one can't be led back to


def test_too_many_below_each_other(live):
    live.update({i: calling(i + 1) for i in range(1, MAX_DEPTH)})
    live[MAX_DEPTH] = started_by_another()
    assert found(line(child(1))) == []
    live[MAX_DEPTH], live[MAX_DEPTH + 1] = calling(MAX_DEPTH + 1), started_by_another()
    assert found(line(child(1))) == issue("workflow_too_deep")
    # others that lead to each other never end either
    live.clear()
    live.update({5: calling(6), 6: calling(5)})
    assert found(line(child(5))) == issue("workflow_too_deep")


def test_one_below_that_needs_who_sent_it(live, monkeypatch):
    live[5] = calling(6)
    live[6] = line(node("ask", "approval", approvers=[{"kind": "manager"}]), trigger={"events": [], "form_id": None})
    assert found(line(child(5))) == []
    monkeypatch.setitem(FORMS, (ORG, 7), a_form(settings={"anonymous": True}))
    assert found(line(child(5))) == issue("workflow_needs_requester")


def test_one_below_that_waits_for_a_grade_needs_a_scored_form(live, monkeypatch):
    live[5] = calling(6)
    live[6] = line(node("w", "wait", event="submission.graded"), trigger={"events": [], "form_id": None})
    assert found(line(child(5))) == issue("wait_never_graded")
    monkeypatch.setitem(FORMS, (ORG, 7), a_form(type="exam"))
    assert found(line(child(5))) == []


def test_a_child_cannot_return_the_response(live):
    doc = line(node("ask", "approval", approvers=[ASK], on_reject="return"), trigger={"events": []})
    assert found(doc) == [("return_in_sub", "ask", None, "config.on_reject")]


def test_how_it_ended_can_be_read(live):
    live[5] = started_by_another()
    doc = line(child(5), node("c", "condition", branches=[
        {"id": "b", "when": {"==": [{"var": "decisions.sub.outcome"}, "approved"]}},
    ]))
    assert found(doc) == []
