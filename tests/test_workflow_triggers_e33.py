"""E3.3: which workflows an event starts (triggers.py), what their rules read
(context.py) and which way a condition goes (conditions.py). Read-only."""

import pytest
from loguru import logger

from modules.calendars import repository as calendars_repo
from modules.employees.model import Employee
from modules.events.model import OutboxEvent
from modules.forms.model import FormField
from modules.results import repository as results_repo
from modules.submissions import repository as subs_repo
from modules.units import repository as units_repo
from modules.units.model import Unit
from modules.workflows import conditions, context, triggers
from modules.workflows import repository as workflows_repo
from modules.workflows.document import ConditionNode
from modules.workflows.model import Workflow, WorkflowVersion
from tests.conftest import make_form, make_submission, republish

ORG, OTHER = 10, 20


def questions():
    def field(id, key, type, **extra):
        return FormField(id=id, key=key, question=key, type=type, order=id, is_required=False, score_weight=0.0, **extra)

    return [
        field(1, "leave_type", "single_choice", options=["Annual", "Sick"]),
        field(2, "start_date", "date"),
        field(3, "end_date", "date"),
        field(4, "rating", "rating"),
        field(5, "visit", "choice_grid", config={"rows": ["Clean", "Fast"], "columns": ["Yes", "No"]}),
        field(6, "reason", "long_text"),
    ]


@pytest.fixture
def form():
    form = make_form(published=False, type="questionnaire", sections=None, settings={})
    form.fields = questions()
    republish(form)
    return form


@pytest.fixture
def submission(form):
    employee = Employee(id=2, organisation_id=ORG, unit_id=40, role_id=6, username="eman",
                        first_name="Eman", last_name="Engineer", email="eman@acme.io")
    submission = make_submission(
        form, status="submitted", employee=employee,
        answers={"1": "Annual", "2": "2026-12-01", "3": "2026-12-09", "4": "2", "5": {"Clean": "No"}},
        hidden_fields={"region": "north"},
    )
    return submission


@pytest.fixture(autouse=True)
def rows(monkeypatch, submission):
    """What the repositories have: unit rows, the submission, live workflows."""
    units = {
        40: Unit(id=40, organisation_id=ORG, name="Engineering", type="department"),
        50: Unit(id=50, organisation_id=ORG, name="Mall", type="branch"),
        60: Unit(id=60, organisation_id=OTHER, name="Theirs", type="branch"),
    }
    live: list = []
    asked: list = []

    def live_versions(db, organisation_id):
        asked.append(organisation_id)
        return [(w, v) for w, v in live if w.organisation_id == organisation_id]

    monkeypatch.setattr(units_repo, "get_unit", lambda db, uid: units.get(uid))
    monkeypatch.setattr(results_repo, "unit_of_values", lambda db, sid: 40)
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: submission if sid == submission.id else None)
    monkeypatch.setattr(calendars_repo, "get", lambda db, organisation_id: None)  # the default calendar
    monkeypatch.setattr(calendars_repo, "get_for_unit", lambda db, organisation_id, unit_id: None)
    monkeypatch.setattr(workflows_repo, "live_versions", live_versions)
    live_versions.live, live_versions.asked = live, asked
    return live_versions


def add(rows, id=1, *, organisation_id=ORG, draft=None, document=None, **config):
    config = {"form_id": 7, **config}
    document = document if document is not None else {
        "schema": "workflow/1.0", "nodes": [{"id": "start", "type": "trigger", "config": config}],
    }
    workflow = Workflow(id=id, organisation_id=organisation_id, name=f"W{id}", status="live", draft=draft or {})
    version = WorkflowVersion(id=id * 100, workflow_id=id, number=1, document=document)
    rows.live.append((workflow, version))
    return workflow, version


def an_event(event_type="submission.submitted", **overrides):
    data = dict(id=1, event_type=event_type, aggregate_type="submission", aggregate_id=500, organisation_id=ORG,
                payload={"submission_id": 500, "form_id": 7})
    return OutboxEvent(**{**data, **overrides})


def started(event=None):
    return [m.workflow.id for m in triggers.matching(None, event or an_event())]


# --- which workflows start ---


def test_the_leave_workflow_starts_with_its_fields(rows, submission):
    workflow, version = add(
        rows, filter={"==": [{"var": "q.leave_type"}, "Annual"]},
        fields={"days": {"days_between": [{"var": "q.start_date"}, {"var": "q.end_date"}]}, "who": {"var": "requester.id"}},
    )
    [match] = triggers.matching(None, an_event())
    assert match == triggers.Match(workflow, version, submission, {"days": 8, "who": 2}, requester_id=2, unit_id=40)


def test_a_score_below_three(rows, submission):
    add(rows, events=["submission.graded"], filter={"<": [{"var": "submission.score"}, 3]})
    graded = an_event("submission.graded")
    submission.scores = {"scored": True, "pending": []}
    for score, expected in ((2.5, [1]), (3, []), (80, []), (None, [])):
        submission.score = score
        assert started(graded) == expected, score


def test_a_score_that_means_nothing_yet_is_null(rows, submission):
    add(rows, filter={"<": [{"var": "submission.score"}, 3]})
    submission.score = 0
    # an unscored form stores 0
    submission.scores = {"scored": False}
    assert started() == []
    # an answer still waits for a grader
    submission.scores = {"scored": True, "pending": [6]}
    assert started() == []
    # unless a grader set the whole score
    submission.scores = {"scored": True, "pending": [6], "overridden": True}
    assert started() == [1]


@pytest.mark.parametrize("event_type", triggers.EVENTS)
def test_each_event_starts_only_who_waits_for_it(rows, event_type):
    for i, waited in enumerate(triggers.EVENTS, start=1):
        add(rows, i, events=[waited])
    add(rows, 9, events=list(triggers.EVENTS))
    assert started(an_event(event_type)) == [triggers.EVENTS.index(event_type) + 1, 9]


def test_other_events_ask_nothing(rows):
    add(rows)
    assert started(an_event("submission.edited")) == []
    assert started(an_event("form.published", aggregate_type="form")) == []
    assert started(an_event(organisation_id=None)) == []
    assert rows.asked == []


def test_only_workflows_of_this_form_start(rows):
    add(rows, 1, form_id=8)
    add(rows, 2)
    add(rows, 3, form_id=None)
    assert started() == [2]


def test_a_workflow_without_events_is_never_started_by_one(rows):
    add(rows, 1, events=[])
    add(rows, 2, events=[], form_id=None)
    assert [started(an_event(e)) for e in triggers.EVENTS] == [[], [], []]


def test_the_published_document_is_read_never_the_draft(rows):
    draft = {"nodes": [{"id": "start", "type": "trigger", "config": {"form_id": 7}}]}
    add(rows, draft=draft, form_id=8)
    assert started() == []


def test_another_organisations_workflows_never_start(rows):
    add(rows, 1, organisation_id=OTHER)
    add(rows, 2)
    assert started() == [2]
    assert rows.asked == [ORG]


def test_a_submission_of_another_organisation_starts_nothing(rows, submission):
    add(rows, 1, organisation_id=OTHER)
    # an event that claims organisation 20 over organisation 10's submission
    assert started(an_event(organisation_id=OTHER)) == []


def test_a_deleted_submission_starts_nothing(rows):
    add(rows)
    assert started(an_event(aggregate_id=501)) == []


def test_a_broken_workflow_does_not_stop_the_others(rows, submission):
    submission.hidden_fields = {"huge": 10 ** 400}  # too big for a float: the rule raises
    add(rows, 1, document={"schema": "workflow/9.0", "nodes": []})
    add(rows, 2, document={"nodes": [{"id": "start", "type": "trigger", "config": {"filter": {"nope": 1}}}]})
    add(rows, 3, document=[])
    add(rows, 4, filter={"+": [{"var": "hidden.huge"}, 1]})
    add(rows, 5, fields={"x": {"+": [{"var": "hidden.huge"}, 1]}})
    add(rows, 6)
    lines: list[str] = []
    sink = logger.add(lines.append, format="{message}")
    try:
        assert started() == [6]
    finally:
        logger.remove(sink)
    assert [line.split(" skipped")[0].strip() for line in lines] == [f"workflow {i} version 1" for i in (1, 2, 3, 4, 5)]


# --- what rules read ---


def build(submission, **kwargs):
    return context.build(None, submission, organisation_id=ORG, **kwargs)


def test_the_data_of_an_employees_response(submission):
    data = build(submission, fields={"days": 8}, decisions={"manager": {"outcome": "approved"}})
    assert data == {
        "q": {"leave_type": "Annual", "start_date": "2026-12-01", "end_date": "2026-12-09", "rating": 2,
              "visit": {"0": "No"}, "reason": None},
        "hidden": {"region": "north"},
        "submission": {"id": 500, "score": None, "status": "submitted", "attempt_number": 1},
        "requester": {"id": 2, "unit": 40, "role": 6},
        "subject": {"id": None, "unit": None},
        "unit": {"id": 40, "name": "Engineering", "type": "department"},
        "fields": {"days": 8},
        "decisions": {"manager": {"outcome": "approved"}},
        "calendar": {"weekend": [5, 6], "holidays": []},
    }


def test_the_unit_is_the_subjects_when_there_is_one(submission):
    submission.subject_employee_id, submission.subject_unit_id = 9, 50
    data = build(submission)
    assert data["subject"] == {"id": 9, "unit": 50}
    assert data["unit"] == {"id": 50, "name": "Mall", "type": "branch"}
    assert data["requester"]["unit"] == 40


def test_another_organisations_unit_is_not_read(submission):
    submission.subject_unit_id = 60
    assert build(submission)["unit"] == {"id": None, "name": None, "type": None}


def test_a_customer_has_no_requester(submission, monkeypatch):
    monkeypatch.setattr(results_repo, "unit_of_values", lambda db, sid: None)
    submission.employee, submission.user_id, submission.customer_id = None, None, 50
    submission.contact = {"email": "c@example.com", "first_name": "Cara"}
    data = build(submission)
    assert data["requester"] == {"id": None, "unit": None, "role": None}
    assert data["unit"]["id"] is None
    assert "Cara" not in str(data) and "example.com" not in str(data)


def test_an_anonymous_response_tells_nothing_about_who_sent_it(submission, form):
    nobody = {"id": None, "unit": None, "role": None}
    # answered anonymously: only a keyed stand-in is stored
    submission.employee, submission.user_id, submission.respondent_key = None, None, "keyed"
    data = build(submission)
    # its rows were stored under the respondent's unit (40), which isn't told
    assert data["requester"] == nobody and data["unit"]["id"] is None
    assert "keyed" not in str(data)
    # the branch it is about is not who sent it
    submission.subject_unit_id = 50
    assert build(submission)["unit"]["id"] == 50


def test_a_form_made_anonymous_later_hides_its_older_responses(submission, form):
    form.settings = {"anonymous": True}
    data = build(submission)
    assert data["requester"] == {"id": None, "unit": None, "role": None} and data["unit"]["id"] is None


def test_answers_are_read_against_the_version_answered(submission, form):
    # the question was deleted and the form published again since
    form.fields = [f for f in form.fields if f.key != "leave_type"]
    republish(form)
    assert build(submission)["q"]["leave_type"] == "Annual"


@pytest.mark.parametrize("path, ref", [
    ("q.leave_type", ("q", "leave_type", None)),
    ("q.visit.1", ("q", "visit", 1)),
    ("hidden.region", ("hidden", "region", None)),
    ("decisions.node-1.comment", ("decisions", "node-1", None)),
    ("fields.days", ("fields", "days", None)),
    ("unit.name", ("unit", "name", None)),
    ("respondent.unit", None), ("requester.name", None), ("fields.a.b", None), ("decisions.a.when", None),
    ("fields.days\n", None), ("q", None), ("", None),
])
def test_paths(path, ref):
    found = context.parse_ref(path)
    assert (None if found is None else (found.root, found.name, found.row)) == ref


# --- conditions ---


def condition(*whens):
    return ConditionNode.model_validate({"id": "c", "type": "condition", "config": {
        "branches": [{"id": f"b{i}", "when": when} for i, when in enumerate(whens)],
    }})


def test_the_first_branch_that_holds_is_taken(submission):
    node = condition({">": [{"var": "fields.days"}, 20]}, {">": [{"var": "fields.days"}, 5]}, True)
    for days, choice in ((30, ("b0", 0)), (8, ("b1", 1)), (1, ("b2", 2))):
        assert conditions.choose(node, build(submission, fields={"days": days})) == conditions.Choice(*choice)


def test_no_branch_holds_is_the_default(submission):
    data = build(submission)
    # a missing answer, a missing decision and an empty branch never hold
    node = condition({">": [{"var": "q.nothing"}, 1]}, {"==": [{"var": "decisions.hr.outcome"}, "approved"]}, None,
                     {"var": "q.reason"})
    assert conditions.choose(node, data) == conditions.Choice("default", None)
    assert conditions.choose(condition(), data) == conditions.Choice("default", None)
    # but a rule can ask for one
    assert conditions.choose(condition({"empty": {"var": "q.reason"}}), data).port == "b0"


def test_a_condition_reads_earlier_decisions_the_requester_and_the_unit(submission):
    data = build(submission, decisions={"manager": {"outcome": "rejected", "by": 3, "comment": "Busy"}})
    node = condition({"and": [
        {"==": [{"var": "decisions.manager.outcome"}, "rejected"]},
        {"==": [{"var": "requester.role"}, 6]},
        {"==": [{"var": "unit.type"}, "department"]},
        {"==": [{"var": "q.visit.0"}, "No"]},
    ]})
    assert conditions.choose(node, data) == conditions.Choice("b0", 0)
