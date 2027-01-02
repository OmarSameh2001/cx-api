"""E3.3: what stops a workflow from being published (modules/workflows/checks.py).
Every issue names its node, and another organisation's row reads as missing."""

import ast
import pathlib
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from common import i18n
from modules.employees import repository as employees_repo
from modules.forms import repository as forms_repo
from modules.notifications import templates
from modules.roles import repository as roles_repo
from modules.units import repository as units_repo
from modules.workflows import checks, engine
from modules.workflows import repository as workflows_repo
from modules.workflows.document import MAX_NODES, WorkflowDocument

ORG, OTHER = 10, 20
# the queries themselves, before this file's fixture stands in for them
published_snapshots = forms_repo.published_snapshots
role_ids = roles_repo.ids_in_organisation
active_employee_ids = employees_repo.active_ids_in_organisation


def a_form(*fields, **live):
    """A row of forms_repo.published_snapshots."""
    return SimpleNamespace(**{
        "id": 1, "type": "questionnaire", "is_active": True, "submitter_type": ["employee"],
        "settings": {"hidden_fields": [{"key": "region"}]}, "snapshot": {"fields": list(fields)}, **live,
    })


LEAVE_FORM = a_form(
    {"id": 1, "key": "leave_type", "type": "single_choice"},
    {"id": 2, "key": "start_date", "type": "date"},
    {"id": 3, "key": "end_date", "type": "date"},
    {"id": 4, "key": "intro", "type": "heading"},
    {"id": 5, "key": "days", "type": "choice_grid", "config": {"rows": ["May", "June"]}},
    {"id": 6, "key": "order", "type": "ranking", "options": ["A", "B"]},
)
# (organisation, id) of everything that exists
FORMS = {(ORG, 7): LEAVE_FORM, (ORG, 8): a_form(), (OTHER, 70): LEAVE_FORM}
ROWS = {
    "role": {(ORG, 1), (OTHER, 11)},
    "unit": {(ORG, 2), (OTHER, 12)},
    "employee": {(ORG, 3), (OTHER, 13)},
    "workflow": {(ORG, 4), (ORG, 99), (OTHER, 14)},
}


def node(id, type, **config):
    return {"id": id, "type": type, "config": config}


def edge(source, target, port="next", **extra):
    return {"id": f"{source}-{port}-{target}", "source": source, "port": port, "target": target, **extra}


def leave_workflow() -> dict:
    """The manager approves, HR too when it is longer than 5 days, and the
    requester is told. A rejection goes back to a form, up to three times."""
    message = {"title": "Leave", "body": {"var": "decisions.manager.comment"}}
    return {
        "schema": "workflow/1.0",
        "nodes": [
            node("start", "trigger", form_id=7,
                 filter={"!=": [{"var": "q.leave_type"}, "Unpaid"]},
                 fields={"days": {"days_between": [{"var": "q.start_date"}, {"var": "q.end_date"}]}}),
            node("manager", "approval", approvers=[{"kind": "manager"}]),
            node("fix", "form", form_id=8, assignee={"kind": "requester"}),
            node("long", "condition", branches=[
                {"id": "b1", "label": "Long leave", "when": {">": [{"var": "fields.days"}, 5]}},
            ]),
            node("hr", "approval", approvers=[
                {"kind": "role", "role_id": 1, "unit_id": 2}, {"kind": "employee", "employee_id": 3},
            ], on_reject="return"),
            node("mark", "action", run={"action": "submission.set_review_status", "status": "approved"}),
            node("tell", "notify", recipients=[{"kind": "requester"}], template="system.message", params=message),
            node("pause", "wait", duration={"amount": 1, "unit": "days"}),
            node("next", "sub_workflow", workflow_id=4, inputs={"days": {"var": "fields.days"}}),
            node("todo", "task", assignees=[{"kind": "unit_head", "unit_id": 2}]),
            node("done", "end"),
        ],
        "edges": [
            edge("start", "manager"),
            edge("manager", "long", "approved"),
            edge("manager", "fix", "rejected"),
            edge("fix", "manager", max_passes=3),
            edge("long", "hr", "b1"),
            edge("long", "mark", "default"),
            edge("hr", "mark", "approved"),
            edge("mark", "tell"),
            edge("tell", "pause"),
            edge("pause", "next"),
            edge("next", "todo"),
            edge("todo", "done"),
        ],
    }


def score_workflow() -> dict:
    """A score below 3 becomes a task for the unit's head."""
    return {
        "schema": "workflow/1.0",
        "nodes": [
            node("start", "trigger", form_id=7, events=["submission.graded"],
                 filter={"<": [{"var": "submission.score"}, 3]}),
            node("call", "task", assignees=[{"kind": "unit_head", "of": "subject"}]),
            node("done", "end"),
        ],
        "edges": [edge("start", "call"), edge("call", "done")],
    }


def started_by_another(**trigger) -> dict:
    """A workflow that only another one starts."""
    return {"schema": "workflow/1.0", "nodes": [node("start", "trigger", events=[], **trigger), node("done", "end")],
            "edges": [edge("start", "done")]}


@pytest.fixture(autouse=True)
def queries(monkeypatch):
    """The repositories over FORMS and ROWS; the list says which were asked."""
    asked = []

    def ids(kind):
        def find(db, ids, organisation_id):
            asked.append(kind)
            return {i for i in ids if (organisation_id, i) in ROWS[kind]}
        return find

    def snapshots(db, form_ids, organisation_id):
        asked.append("form")
        return {i: FORMS[organisation_id, i] for i in form_ids if (organisation_id, i) in FORMS}

    monkeypatch.setattr(forms_repo, "published_snapshots", snapshots)
    # a test may change what a form is set to
    monkeypatch.setitem(FORMS, (ORG, 7), SimpleNamespace(**vars(LEAVE_FORM)))
    monkeypatch.setitem(FORMS, (ORG, 8), a_form())
    monkeypatch.setattr(roles_repo, "ids_in_organisation", ids("role"))
    monkeypatch.setattr(units_repo, "unit_ids_in_organisation", ids("unit"))
    monkeypatch.setattr(employees_repo, "active_ids_in_organisation", ids("employee"))
    find = ids("workflow")
    monkeypatch.setattr(workflows_repo, "live_documents", lambda db, wanted, organisation_id: {
        i: started_by_another() for i in find(db, wanted, organisation_id)
    })
    return asked


def run(document, organisation_id=ORG, workflow_id=99):
    return checks.check(None, WorkflowDocument.model_validate(document),
                        organisation_id=organisation_id, workflow_id=workflow_id)


def found(document, **kwargs):
    return [(i.code.removeprefix("workflow_checks."), i.node_id, i.edge_id, i.field) for i in run(document, **kwargs)]


def config_of(document, node_id) -> dict:
    return next(n for n in document["nodes"] if n["id"] == node_id)["config"]


def test_complete_workflows_have_no_issues(queries):
    assert run(leave_workflow()) == []
    # one query per kind of reference, however many nodes refer to it
    assert sorted(queries) == ["employee", "form", "role", "unit", "workflow"]
    queries.clear()
    assert run(score_workflow()) == []
    assert queries == ["form"]


def test_a_step_nothing_runs_yet_cannot_be_published(monkeypatch):
    # every type a document may hold runs; a trigger is where an instance starts
    types = {n["type"] for n in leave_workflow()["nodes"]}
    assert checks.UNSUPPORTED == types - {"trigger"} - set(engine.EXECUTORS) == set()
    monkeypatch.setattr(checks, "UNSUPPORTED", frozenset({"form", "wait", "sub_workflow"}))
    assert found(leave_workflow()) == [("step_not_supported", id, None, None) for id in ("fix", "pause", "next")]
    assert run(score_workflow()) == []


# --- the graph ---


def test_an_empty_document():
    assert found({}) == [("no_trigger", None, None, None), ("no_end", None, None, None)]


def test_each_extra_trigger_is_named():
    doc = score_workflow()
    doc["nodes"].append(node("again", "trigger", form_id=7))
    doc["edges"].append(edge("again", "call"))
    assert found(doc) == [("several_triggers", "again", None, None)]


def test_a_port_needs_exactly_one_edge():
    doc = leave_workflow()
    doc["edges"] = [e for e in doc["edges"] if e["id"] != "long-b1-hr"]
    doc["edges"].append({**edge("mark", "done"), "id": "second"})
    assert found(doc) == [
        ("port_used_twice", "mark", "second", None), ("port_unconnected", "long", None, None),
        ("unreachable", "hr", None, None),
    ]
    # a branch is called what its author called it
    assert run(doc)[1].params == {"port": "Long leave"}


def test_an_edge_from_a_port_the_node_does_not_have():
    doc = leave_workflow()
    # "hr" returns to the requester, so it has no "rejected" port
    doc["edges"].append(edge("hr", "done", "rejected"))
    assert found(doc) == [("unknown_port", "hr", "hr-rejected-done", None)]


def test_an_edge_into_the_trigger():
    doc = score_workflow()
    doc["edges"][1]["target"] = "start"
    assert ("edge_into_trigger", "start", "call-next-done", None) in found(doc)


def test_an_unreachable_node():
    doc = score_workflow()
    doc["nodes"].append(node("lost", "wait", duration={"amount": 1, "unit": "hours"}))
    doc["edges"].append(edge("lost", "done"))
    assert found(doc) == [("unreachable", "lost", None, None)]


def test_a_node_that_cannot_reach_an_end():
    doc = leave_workflow()
    doc["nodes"] += [node("a", "wait", duration={"amount": 1, "unit": "hours"}),
                     node("b", "wait", duration={"amount": 1, "unit": "hours"})]
    next(e for e in doc["edges"] if e["id"] == "long-default-mark")["target"] = "a"
    doc["edges"] += [edge("a", "b"), edge("b", "a", max_passes=2)]
    # bounded, so not an endless loop, but still no way out of it
    assert found(doc) == [("never_ends", "a", None, None), ("never_ends", "b", None, None)]


def test_an_unbounded_loop_names_a_node_on_it():
    doc = leave_workflow()
    next(e for e in doc["edges"] if e["id"] == "fix-next-manager").pop("max_passes")
    # not "start", which only leads to the loop
    assert found(doc) == [("unbounded_loop", "manager", None, None)]


def test_separate_loops_are_each_named_and_a_node_can_loop_to_itself():
    doc = leave_workflow()
    next(e for e in doc["edges"] if e["id"] == "fix-next-manager").pop("max_passes")
    config_of(doc, "hr")["on_reject"] = "route"
    doc["edges"].append(edge("hr", "hr", "rejected"))
    assert found(doc) == [("unbounded_loop", "manager", None, None), ("unbounded_loop", "hr", None, None)]


def test_a_loop_inside_a_bounded_one_still_counts():
    doc = leave_workflow()
    config_of(doc, "hr")["on_reject"] = "route"
    # manager -> long -> hr -> manager has no limit; manager <-> fix has one
    doc["edges"].append(edge("hr", "manager", "rejected"))
    assert found(doc) == [("unbounded_loop", "manager", None, None)]
    doc["edges"][-1]["max_passes"] = 1
    assert found(doc) == []


def test_the_longest_chain_allowed():
    waits = [f"w{i}" for i in range(MAX_NODES - 2)]
    ids = ["start", *waits, "done"]
    doc = {
        "nodes": [node("start", "trigger", form_id=7),
                  *(node(w, "wait", duration={"amount": 1, "unit": "days"}) for w in waits), node("done", "end")],
        "edges": [edge(a, b) for a, b in zip(ids, ids[1:])],
    }
    assert run(doc) == []
    doc["edges"][-1]["target"] = waits[0]
    assert ("unbounded_loop", "w0", None, None) in found(doc)


# --- settings still empty ---

ROLE, EMPLOYEE = {"kind": "role"}, {"kind": "employee"}


@pytest.mark.parametrize("node_id, change, code, field", [
    ("start", {"form_id": None, "filter": None, "fields": {"days": 1}}, "form_missing", "config.form_id"),
    ("long", {"branches": [{"id": "b1"}]}, "branch_rule_missing", "config.branches.0.when"),
    ("manager", {"approvers": []}, "approvers_missing", "config.approvers"),
    ("manager", {"approvers": [{"kind": "manager"}, ROLE]}, "role_missing", "config.approvers.1.role_id"),
    ("todo", {"assignees": [EMPLOYEE]}, "employee_missing", "config.assignees.0.employee_id"),
    ("todo", {"assignees": []}, "assignees_missing", "config.assignees"),
    ("fix", {"form_id": None}, "form_missing", "config.form_id"),
    ("fix", {"assignee": None}, "assignees_missing", "config.assignee"),
    ("fix", {"assignee": ROLE}, "role_missing", "config.assignee.role_id"),
    ("mark", {"run": None}, "action_missing", "config.run"),
    ("mark", {"run": {"action": "submission.set_review_status"}}, "status_missing", "config.run.status"),
    ("tell", {"recipients": []}, "recipients_missing", "config.recipients"),
    ("tell", {"template": None}, "template_missing", "config.template"),
    ("tell", {"channels": []}, "channels_missing", "config.channels"),
    ("pause", {"duration": None}, "wait_missing", "config"),
    ("next", {"workflow_id": None}, "workflow_missing", "config.workflow_id"),
])
def test_missing_settings(node_id, change, code, field):
    doc = leave_workflow()
    config_of(doc, node_id).update(change)
    assert found(doc) == [(code, node_id, None, field)]


def test_a_condition_needs_a_branch():
    doc = score_workflow()
    doc["nodes"].append(node("which", "condition"))
    doc["edges"][0]["target"] = "which"
    doc["edges"].append(edge("which", "call", "default"))
    assert found(doc) == [("branches_missing", "which", None, "config.branches")]


def test_a_node_just_dropped_on_the_canvas_is_named_not_refused():
    for type_ in ("trigger", "condition", "approval", "task", "form", "action", "notify", "wait", "sub_workflow"):
        issues = run({"nodes": [{"id": "n", "type": type_}]})
        assert any(i.node_id == "n" and i.field for i in issues), type_


# --- escalations (E3.6) ---

LATE = "config.deadline.escalation"


def escalating(escalation, node_id="manager", **more):
    doc = leave_workflow()
    config_of(doc, node_id).update(deadline={"amount": 8, "escalation": escalation}, **more)
    return doc


@pytest.mark.parametrize("node_id, escalation, code, field", [
    ("manager", {"kind": "notify"}, "recipients_missing", f"{LATE}.recipients"),
    ("todo", {"kind": "notify"}, "recipients_missing", f"{LATE}.recipients"),
    ("manager", {"kind": "notify", "recipients": [{"kind": "manager"}, ROLE]}, "role_missing",
     f"{LATE}.recipients.1.role_id"),
    ("manager", {"kind": "notify", "recipients": [EMPLOYEE]}, "employee_missing",
     f"{LATE}.recipients.0.employee_id"),
    ("manager", {"kind": "notify", "recipients": [{**ROLE, "role_id": 11}]}, "role_not_found",
     f"{LATE}.recipients.0.role_id"),
    ("todo", {"kind": "notify", "recipients": [{**EMPLOYEE, "employee_id": 13}]}, "employee_not_found",
     f"{LATE}.recipients.0.employee_id"),
    ("manager", {"kind": "reassign", "to": {"kind": "unit_head", "unit_id": 12}}, "unit_not_found",
     f"{LATE}.to.unit_id"),
])
def test_who_an_escalation_goes_to_is_checked_like_anyone(node_id, escalation, code, field):
    assert found(escalating(escalation, node_id)) == [(code, node_id, None, field)]


@pytest.mark.parametrize("mode, issues", [
    ("any", []), ("sequential", []), ("all", ["reassign_votes"]), ("majority", ["reassign_votes"]),
])
def test_one_person_cannot_take_over_the_votes_of_several(mode, issues):
    doc = escalating({"kind": "reassign"}, mode=mode)
    assert found(doc) == [(code, "manager", None, LATE) for code in issues]
    # telling somebody is always possible
    assert found(escalating({"kind": "notify", "recipients": [{"kind": "manager"}]}, mode=mode)) == []


def test_telling_somebody_needs_a_channel():
    doc = escalating({"kind": "notify", "recipients": [{"kind": "manager"}]})
    config_of(doc, "manager")["channels"] = []
    assert found(doc) == [("channels_missing", "manager", None, "config.channels")]


def test_a_late_approval_of_an_anonymous_response_goes_to_no_head():
    FORMS[ORG, 7].settings = {"anonymous": True}
    doc = escalating({"kind": "reassign", "to": {"kind": "unit_head", "unit_id": 2}}, "hr")
    assert ("reassign_anonymous", "hr", None, LATE) in found(doc)


def test_a_deadline_alone_needs_nothing_more():
    assert found(escalating(None)) == found(escalating({"kind": "reassign"}, "todo")) == []


def test_an_escalation_that_needs_the_sender_of_an_anonymous_response():
    FORMS[ORG, 7].settings = {"anonymous": True}
    recipients = [{"kind": "requester"}, {"kind": "role", "role_id": 1}, {"kind": "role", "role_id": 1, "unit_id": 2}]
    doc = escalating({"kind": "notify", "recipients": recipients}, "hr")
    config_of(doc, "todo")["deadline"] = {"amount": 1, "escalation": {"kind": "reassign"}}
    assert [f for f in found(doc) if "deadline" in f[3]] == [
        ("requester_unknown", "hr", None, f"{LATE}.recipients.0"),
        ("requester_unknown", "hr", None, f"{LATE}.recipients.1"), ("requester_unknown", "todo", None, f"{LATE}.to"),
    ]


# --- references ---


@pytest.mark.parametrize("node_id, change, code, field", [
    # an id nobody has, then one of another organisation: the same answer
    *(("start", {"form_id": i}, "form_not_found", "config.form_id") for i in (555, 70)),
    *(("fix", {"form_id": i}, "form_not_found", "config.form_id") for i in (555, 70)),
    *(("manager", {"approvers": [{"kind": "role", "role_id": i}]}, "role_not_found", "config.approvers.0.role_id")
      for i in (555, 11)),
    *(("manager", {"approvers": [{"kind": "unit_head", "unit_id": i}]}, "unit_not_found",
       "config.approvers.0.unit_id") for i in (555, 12)),
    *(("todo", {"assignees": [{"kind": "employee", "employee_id": i}]}, "employee_not_found",
       "config.assignees.0.employee_id") for i in (555, 13)),
    *(("tell", {"recipients": [{"kind": "role", "role_id": 1, "unit_id": i}]}, "unit_not_found",
       "config.recipients.0.unit_id") for i in (555, 12)),
    *(("next", {"workflow_id": i}, "workflow_not_found", "config.workflow_id") for i in (555, 14)),
])
def test_what_is_missing_or_another_organisations_reads_the_same(node_id, change, code, field):
    doc = leave_workflow()
    config_of(doc, node_id).update(change)
    assert found(doc) == [(code, node_id, None, field)]
    [issue] = run(doc)
    assert list(issue.params) == ["id"]


def test_the_organisation_given_is_the_one_asked_about():
    codes = {c for c, *_ in found(leave_workflow(), organisation_id=OTHER)}
    assert codes == {"form_not_found", "role_not_found", "unit_not_found", "employee_not_found", "workflow_not_found"}


def test_a_workflow_cannot_run_itself():
    doc = leave_workflow()
    # it is live, but it's this one
    config_of(doc, "next")["workflow_id"] = 99
    assert found(doc) == [("workflow_itself", "next", None, "config.workflow_id")]


def test_templates_and_their_placeholders():
    doc = leave_workflow()
    tell = config_of(doc, "tell")
    tell["template"] = "nothing.here"
    assert found(doc) == [("template_not_found", "tell", None, "config.template")]
    tell.update(template="system.message", params={"title": "Call them", "body": None})
    assert found(doc) == [("placeholder_missing", "tell", None, "config.params.body")]


def test_only_templates_open_to_workflows_can_be_sent():
    assert checks.WORKFLOW_TEMPLATES <= set(templates.TEMPLATES)
    refused = set(templates.TEMPLATES) - checks.WORKFLOW_TEMPLATES
    assert {"password.reset", "security.identity_linked", "form.invitation"} <= refused
    for template in refused:
        doc = leave_workflow()
        config_of(doc, "tell")["template"] = template
        assert found(doc) == [("template_not_found", "tell", None, "config.template")], template


def test_a_deactivated_form_can_trigger_but_not_be_answered():
    FORMS[ORG, 7].is_active = False
    assert found(leave_workflow()) == []
    FORMS[ORG, 8].is_active = False
    assert found(leave_workflow()) == [("form_inactive", "fix", None, "config.form_id")]


# --- who sent it ---


@pytest.mark.parametrize("live", [
    {"settings": {"anonymous": True}},
    {"submitter_type": ["customer"]},
    {"submitter_type": None},
])
def test_steps_that_need_a_requester_the_form_never_has(live):
    vars(FORMS[ORG, 7]).update(live)
    doc = leave_workflow()
    # fine: another person's, a unit or role by its id, and who it is about
    config_of(doc, "todo")["assignees"] += [
        {"kind": "unit_head"}, {"kind": "role", "role_id": 1}, {"kind": "manager", "of": "subject"},
        {"kind": "unit_head", "of": "subject"},
    ]
    assert found(doc) == [
        ("requester_unknown", "manager", None, "config.approvers.0"),
        ("requester_unknown", "fix", None, "config.assignee"),
        ("return_to_nobody", "hr", None, "config.on_reject"),
        ("requester_unknown", "tell", None, "config.recipients.0"),
        ("requester_unknown", "todo", None, "config.assignees.1"),
        ("requester_unknown", "todo", None, "config.assignees.2"),
    ]


@pytest.mark.parametrize("live", [
    {"submitter_type": ["employee", "customer"]},
    # an exam is never anonymous, whatever its settings say
    {"type": "exam", "settings": {"anonymous": True}},
])
def test_a_form_that_may_have_a_requester(live):
    vars(FORMS[ORG, 7]).update(live)
    doc = leave_workflow()
    # an exam's answers never change, so it can't be sent back (E3.5)
    returned = [("return_exam", "hr", None, "config.on_reject")] if live.get("type") == "exam" else []
    assert found(doc) == returned


# --- started only by another workflow ---


def test_without_events_no_form_is_needed():
    doc = leave_workflow()
    start = config_of(doc, "start")
    start.update(events=[], form_id=None, filter=None, fields={})
    config_of(doc, "hr")["on_reject"] = "route"
    doc["edges"].append(edge("hr", "done", "rejected"))
    # its fields come from the workflow that starts it
    assert found(doc) == []
    config_of(doc, "long")["branches"][0]["when"] = {"or": [{"var": "q.leave_type"}, {"var": "hidden.region"}]}
    assert found(doc) == [("rule_needs_form", "long", None, "config.branches.0.when")] * 2


def test_without_events_a_form_that_is_given_is_still_checked():
    doc = leave_workflow()
    config_of(doc, "hr")["on_reject"] = "route"
    doc["edges"].append(edge("hr", "done", "rejected"))
    config_of(doc, "start").update(events=[], filter={"var": "q.gone"})
    config_of(doc, "start")["fields"] = {}
    config_of(doc, "long")["branches"][0]["when"] = {"var": "q.gone"}
    assert found(doc) == [
        ("filter_in_sub", "start", None, "config.filter"), ("rule_unknown_question", "start", None, "config.filter"),
        ("rule_unknown_question", "long", None, "config.branches.0.when"),
    ]
    config_of(doc, "start").update(form_id=70, filter=None)
    assert found(doc) == [("form_not_found", "start", None, "config.form_id")]


# --- rules ---


@pytest.mark.parametrize("rule, code", [
    ({"var": "respondent.unit"}, "rule_unknown_reference"),
    ({"var": "customer.email"}, "rule_unknown_reference"),
    ({"var": "submission"}, "rule_unknown_reference"),
    ({"var": "requester.email"}, "rule_unknown_reference"),
    ({"var": ""}, "rule_unknown_reference"),
    ({"var": "decisions.manager"}, "rule_unknown_reference"),
    ({"var": "q.leave_type.0"}, "rule_unknown_row"),
    ({"var": "q.days.2"}, "rule_unknown_row"),
    ({"var": "q.order.2"}, "rule_unknown_row"),
    ({"var": "hidden.regoin"}, "rule_unknown_hidden"),
    ({"var": "decisions.hr.outcome"}, "rule_later_decision"),
    ({"var": "decisions.todo.by"}, "rule_later_decision"),
    ({"var": "q.gone"}, "rule_unknown_question"),
    ({"var": "q.intro"}, "rule_unknown_question"),
    ({"var": "fields.hours"}, "rule_unmapped_field"),
    ({"var": "decisions.nobody.outcome"}, "rule_unknown_decision"),
    ({"var": "decisions.pause.outcome"}, "rule_unknown_decision"),
    ({"var": {"var": "q.leave_type"}}, "rule_computed_path"),
    # read by the default, deep inside
    ({"and": [True, {"not": {"var": ["q.leave_type", {"var": "q.gone"}]}}]}, "rule_unknown_question"),
])
def test_rules_read_only_what_there_is(rule, code):
    doc = leave_workflow()
    config_of(doc, "long")["branches"][0]["when"] = rule
    assert found(doc) == [(code, "long", None, "config.branches.0.when")]


@pytest.mark.parametrize("path", [
    "q.leave_type", "q.days.0", "q.order.1", "hidden.region", "submission.score", "submission.attempt_number",
    "requester.role", "subject.unit", "unit.type", "fields.days", "decisions.manager.outcome",
])
def test_every_root_can_be_read(path):
    doc = leave_workflow()
    config_of(doc, "long")["branches"][0]["when"] = {"var": path}
    assert run(doc) == []


def test_every_place_a_rule_can_be_is_checked():
    bad = {"var": "q.gone"}
    doc = leave_workflow()
    config_of(doc, "start").update(filter=bad, fields={"days": bad})
    config_of(doc, "tell")["params"]["title"] = bad
    config_of(doc, "pause").update(duration=None, until=bad)
    config_of(doc, "next")["inputs"] = {"days": bad}
    assert found(doc) == [
        ("rule_unknown_question", "start", None, "config.filter"),
        ("rule_unknown_question", "start", None, "config.fields.days"),
        ("rule_unknown_question", "tell", None, "config.params.title"),
        ("rule_unknown_question", "pause", None, "config.until"),
        ("rule_unknown_question", "next", None, "config.inputs.days"),
    ]


def test_a_decision_needs_only_some_way_to_the_step_that_reads_it():
    doc = leave_workflow()
    # "hr" is skipped for a short leave
    config_of(doc, "tell")["params"]["body"] = {"var": "decisions.hr.comment"}
    assert found(doc) == []
    # by a loop: the second time round, "hr" has decided
    config_of(doc, "long")["branches"][0]["when"] = {"==": [{"var": "decisions.hr.outcome"}, "rejected"]}
    config_of(doc, "hr")["on_reject"] = "route"
    doc["edges"].append(edge("hr", "manager", "rejected", max_passes=1))
    assert found(doc) == []


@pytest.mark.parametrize("path", ["fields.days", "decisions.manager.outcome"])
def test_a_trigger_cannot_read_what_comes_after_it(path):
    doc = leave_workflow()
    config_of(doc, "start").update(filter={"var": path}, fields={"days": {"var": path}})
    assert found(doc) == [("rule_too_early", "start", None, "config.filter"),
                          ("rule_too_early", "start", None, "config.fields.days")]


# --- what the editor saves before everything is chosen (cx-front, field-mapping.ts) ---

NOTHING = None  # "none": no source chosen
DAYS = [{"working_days_between": [None, {"var": "q.end_date"}]}, {"days_between": [{"var": "q.start_date"}, None]},
        {"working_days_between": [None, None]}, {"+": [1, {"days_between": [None, None]}]}]


def test_a_field_without_a_source_is_named_not_refused_on_save():
    doc = leave_workflow()
    config_of(doc, "start")["fields"] = {"days": 3, "why": NOTHING}
    config_of(doc, "tell")["params"]["extra"] = NOTHING
    config_of(doc, "next")["inputs"] = {"days": NOTHING}
    assert WorkflowDocument.model_validate(doc)  # what a save checks
    assert found(doc) == [
        ("value_missing", "start", None, "config.fields.why"), ("value_missing", "tell", None, "config.params.extra"),
        ("value_missing", "next", None, "config.inputs.days"),
    ]
    # one the message needs is asked for once
    config_of(doc, "tell")["params"].update(extra="x", title=NOTHING)
    config_of(doc, "next")["inputs"] = {}
    config_of(doc, "start")["fields"].pop("why")
    assert found(doc) == [("placeholder_missing", "tell", None, "config.params.title")]


@pytest.mark.parametrize("rule", DAYS)
def test_days_between_dates_that_are_not_chosen(rule):
    doc = leave_workflow()
    config_of(doc, "start")["fields"] = {"days": rule}
    config_of(doc, "tell")["params"]["title"] = rule
    config_of(doc, "next")["inputs"] = {"days": rule}
    assert WorkflowDocument.model_validate(doc)
    assert found(doc) == [("dates_missing", "start", None, "config.fields.days"),
                          ("dates_missing", "tell", None, "config.params.title"),
                          ("dates_missing", "next", None, "config.inputs.days")]


@pytest.mark.parametrize("path, code", [
    ("requester.unit", "rule_unit_missing"), ("subject.unit", "rule_unit_missing"), ("unit.id", "rule_unit_missing"),
    ("requester.role", "rule_role_missing"),
])
@pytest.mark.parametrize("nobody", [0, None])
def test_a_rule_that_compares_with_no_unit_or_role(path, code, nobody):
    doc = leave_workflow()
    branch = config_of(doc, "long")["branches"][0]
    for rule in ({"==": [{"var": path}, nobody]}, {"and": [{"or": [{"!=": [nobody, {"var": path}]}]}]}):
        branch["when"] = rule
        assert found(doc) == [(code, "long", None, "config.branches.0.when")]
    config_of(doc, "start")["filter"] = {"==": [{"var": path}, nobody]}
    assert (code, "start", None, "config.filter") in found(doc)
    # asking whether there is one is a rule like any other
    config_of(doc, "start")["filter"] = None
    for rule in ({"empty": {"var": path}}, {"not": {"empty": {"var": path}}}, {"==": [{"var": "fields.days"}, 0]}):
        branch["when"] = rule
        assert found(doc) == []


@pytest.mark.parametrize("path, kind, mine, theirs", [
    ("requester.unit", "unit", 2, 12), ("subject.unit", "unit", 2, 12), ("unit.id", "unit", 2, 12),
    ("requester.role", "role", 1, 11),
])
def test_a_unit_or_role_only_a_rule_names_must_exist_too(path, kind, mine, theirs):
    doc = leave_workflow()
    branch = config_of(doc, "long")["branches"][0]
    branch["when"] = {"==": [{"var": path}, mine]}
    assert found(doc) == []
    # another organisation's reads as one that doesn't exist, and is named once
    for id in (theirs, 999):
        branch["when"] = {"or": [{"==": [{"var": path}, id]}, {"in": [{"var": path}, [mine, id]]}]}
        [issue] = run(doc)
        assert (issue.code, issue.field) == (f"workflow_checks.{kind}_not_found", "config.branches.0.when")
        assert issue.params == {"id": id}
    # a number that isn't compared isn't an id
    branch["when"] = {"==": [{"if": [{"empty": {"var": path}}, 999, 998]}, {"var": "fields.days"}]}
    assert found(doc) == []


# --- the rest ---


def test_every_code_has_a_message_and_a_test():
    written = {
        n.value for n in ast.walk(ast.parse(pathlib.Path(checks.__file__).read_text(encoding="utf-8")))
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    }
    names = {c.removeprefix("workflow_checks.") for c in i18n.codes() if c.startswith("workflow_checks.")}
    # built from the kind of reference, the rest are written out
    built = {f"{kind}_not_found" for kind in ("form", *ROWS)} | {"rule_unit_missing", "rule_role_missing"}
    built |= {"table_not_found", *(f"column_not_{kind}" for kind in ("number", "boolean", "date", "datetime", "link"))}
    assert names - built <= written
    here = pathlib.Path(__file__)
    tests = "".join(p.read_text(encoding="utf-8") for p in (
        here, here.with_name("test_workflow_checks_e41.py"), here.with_name("test_workflow_tables_e43.py"),
        here.with_name("test_m4_findings.py")))
    assert [n for n in names if f'"{n}"' not in tests] == []


def test_messages_are_filled_in_both_languages():
    doc = leave_workflow()
    config_of(doc, "fix")["form_id"] = 555
    [issue] = run(doc)
    assert i18n.t(issue.code, "en", **issue.params) == "Form 555 doesn't exist, isn't published or is archived"
    assert "555" in i18n.t(issue.code, "ar", **issue.params)


class Statements:
    def __init__(self):
        self.sql = []

    def execute(self, stmt):
        self.sql.append(str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})))
        return self

    def scalars(self):
        return self

    def all(self):
        return []


def test_the_new_queries_are_limited_to_the_organisation():
    db = Statements()
    published_snapshots(db, [7], ORG)
    role_ids(db, [1], ORG)
    active_employee_ids(db, [3], ORG)
    forms, roles, employees = db.sql
    assert "forms.organisation_id = 10" in forms and "forms.is_archived IS false" in forms
    assert "form_versions.id = forms.current_version_id" in forms
    # who may answer it, in the same query
    assert all(f"forms.{c}" in forms for c in ("type", "is_active", "submitter_type", "settings"))
    assert "roles.organisation_id = 10" in roles
    assert "employees.organisation_id = 10" in employees and "employees.is_active IS true" in employees
    # nothing to look for: nothing asked
    assert published_snapshots(db, [], ORG) == {}
    assert role_ids(db, [], ORG) == active_employee_ids(db, [], ORG) == set()
    assert len(db.sql) == 3
