"""E3.9: the workflow templates (workflows/templates.py) and the time to a
decision on dashboards. Nothing here touches a database."""

from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

import db as database
from common.errors import AppError
from modules.dashboards import repository as dashboards_repository
from modules.dashboards.compiler import Scope, compile_query
from modules.dashboards.sources import SHARED
from modules.employees import repository as employees_repo
from modules.employees.model import Employee
from modules.events.model import OutboxEvent
from modules.forms import repository as forms_repo
from modules.forms.model import FormField
from modules.results import repository as results_repo
from modules.results import service as results_service
from modules.results.dto import FilterOption, FilterOptions
from modules.roles import repository as roles_repo
from modules.schemas.dto import Query
from modules.submissions import repository as subs_repo
from modules.units import repository as units_repo
from modules.units.model import Unit
from modules.workflows import checks, deadlines, templates, triggers
from modules.workflows import repository as workflows_repo
from modules.workflows.document import WorkflowDocument
from modules.workflows.model import Workflow, WorkflowVersion
from tests.conftest import employee_token, make_form, make_submission, republish
from tests import test_dashboards_e38 as dashboards_tests
from tests.test_dashboards_e38 import REVIEWER
from tests.test_workflow_tasks_e35 import HR, call, decide, inbox, office, person, refused, signed, tasks  # noqa: F401
from tests.workflow_world import world  # noqa: F401  (a fixture, which the office needs)

ORG = 10
READ = employee_token(id=1, organisation_id=ORG, permissions=["workflows:read"])
OTHERS = employee_token(
    id=2, organisation_id=ORG, permissions=["workflows:update", "workflows:publish", "forms:read"],
)
PG = postgresql.dialect()


def template(key, locale="en"):
    return next(t for t in templates.templates(locale) if t.key == key)


def at(document, path):
    """What a dotted path (as IssueRead.field has it) holds in a node, and
    whether it is there at all."""
    node_id, _, rest = path.partition(":")
    value = next(n for n in document["nodes"] if n["id"] == node_id)
    for part in rest.split("."):
        if isinstance(value, list):
            value = value[int(part)]
        elif part in value:
            value = value[part]
        else:
            return False, None
    return True, value


def filled(key, **ids):
    """The template's document with its `choose` set to rows that exist."""
    one = template(key)
    document = WorkflowDocument.model_validate(one.document).to_json()
    for c in one.choose:
        node = next(n for n in document["nodes"] if n["id"] == c.node_id)
        target = node
        *parents, last = c.field.split(".")
        for part in parents:
            target = target[int(part)] if isinstance(target, list) else target[part]
        target[last] = ids[c.kind]
    return document


# --- the templates ---------------------------------------------------------------


@pytest.mark.parametrize("locale", ["en", "ar"])
def test_each_template_is_a_valid_document(locale):
    assert [t.key for t in templates.templates(locale)] == [
        "leave_request", "corrective_action", "complaint", "expense", "hiring", "onboarding"]
    for one in templates.templates(locale):
        parsed = WorkflowDocument.model_validate(one.document)
        assert parsed.to_json() == one.document
        assert one.name and one.description and all(n.name for n in parsed.nodes)
        assert not [n for n in parsed.nodes if n.type == "trigger" and n.config.form_id is not None]


def test_the_words_come_in_the_callers_language():
    en, ar = template("leave_request"), template("leave_request", "ar")
    assert en.name == "Leave request" and ar.name != en.name
    arabic = lambda text: any("؀" <= ch <= "ۿ" for ch in text)  # noqa: E731
    assert arabic(ar.name) and arabic(ar.description)
    for one in (template("leave_request", "ar"), template("corrective_action", "ar")):
        assert all(arabic(n["name"]) for n in one.document["nodes"])
    [branch] = next(n for n in ar.document["nodes"] if n["id"] == "how_long")["config"]["branches"]
    assert arabic(branch["label"])
    task = next(n for n in template("corrective_action", "ar").document["nodes"] if n["id"] == "follow_up")
    assert arabic(task["config"]["instructions"])
    # the ids and what runs don't change with the language
    assert [n["id"] for n in en.document["nodes"]] == [n["id"] for n in ar.document["nodes"]]
    assert {k: v for k, v in en.document.items() if k != "nodes"} == {k: v for k, v in ar.document.items() if k != "nodes"}


@pytest.mark.parametrize("key", ["leave_request", "corrective_action"])
def test_everything_to_choose_is_there_and_still_null(key):
    one = template(key)
    assert one.choose
    for c in one.choose:
        assert at(one.document, f"{c.node_id}:{c.field}") == (True, None), c


def test_what_there_is_to_choose():
    assert [(c.node_id, c.field, c.kind) for c in template("leave_request").choose] == [
        ("start", "config.form_id", "form"), ("hr", "config.approvers.0.role_id", "role"),
        ("hr", "config.approvers.0.unit_id", "unit"), ("hr", "config.deadline.escalation.to.unit_id", "unit"),
    ]
    assert [(c.node_id, c.field, c.kind) for c in template("corrective_action").choose] == [
        ("start", "config.form_id", "form"),
    ]


def test_the_leave_request_s_shape():
    nodes = {n["id"]: n for n in template("leave_request").document["nodes"]}
    assert list(nodes) == ["start", "manager", "how_long", "hr", "mark_approved", "mark_rejected", "approved", "rejected"]
    assert nodes["start"]["config"]["events"] == ["submission.submitted"]
    assert nodes["start"]["config"]["fields"] == {
        "working_days": {"working_days_between": [{"var": "q.start_date"}, {"var": "q.end_date"}]}}
    assert nodes["manager"]["config"]["approvers"] == [{"kind": "manager", "of": "requester", "levels": 1}]
    assert nodes["hr"]["config"]["approvers"][0]["kind"] == "role"
    for step in ("manager", "hr"):
        config = nodes[step]["config"]
        assert (config["mode"], config["on_reject"], config["comment_required_on_reject"]) == ("any", "route", True)
        assert config["channels"] == ["in_app", "email"]
        assert {k: config["deadline"][k] for k in ("amount", "unit", "clock", "remind_at_percent")} == {
            "amount": 24, "unit": "hours", "clock": "business", "remind_at_percent": 75}
        assert config["deadline"]["escalation"]["kind"] == "reassign"
    assert [nodes[i]["config"]["run"]["status"] for i in ("mark_approved", "mark_rejected")] == ["approved", "rejected"]
    assert [nodes[i]["config"]["outcome"] for i in ("approved", "rejected")] == ["approved", "rejected"]


def test_no_two_steps_overlap_and_the_flow_runs_top_to_bottom():
    for one in templates.templates("en"):
        boxes = [(n["position"]["x"], n["position"]["y"]) for n in one.document["nodes"]]
        assert len(set(boxes)) == len(boxes)
        # a step is 240 wide and 110 high on the canvas
        for i, (x, y) in enumerate(boxes):
            for x2, y2 in boxes[i + 1:]:
                assert abs(x - x2) >= 240 or abs(y - y2) >= 110
        for e in one.document["edges"]:
            ys = {n["id"]: n["position"]["y"] for n in one.document["nodes"]}
            assert ys[e["source"]] < ys[e["target"]]


# --- what the publish check says ----------------------------------------------------


@pytest.fixture
def rows(monkeypatch):
    """A form with the leave questions, and a role and two units that exist."""
    def a_form(*keys):
        return SimpleNamespace(
            id=7, type="questionnaire", is_active=True, submitter_type=["employee"], settings={},
            snapshot={"fields": [{"id": i, "key": k, "type": "date"} for i, k in enumerate(keys, 1)]},
        )

    monkeypatch.setattr(forms_repo, "published_snapshots", lambda db, ids, org: {
        i: a_form("start_date", "end_date", "reason") for i in ids if (org, i) == (ORG, 7)})
    monkeypatch.setattr(roles_repo, "ids_in_organisation", lambda db, ids, org: {i for i in ids if (org, i) == (ORG, 3)})
    monkeypatch.setattr(units_repo, "unit_ids_in_organisation",
                        lambda db, ids, org: {i for i in ids if org == ORG and i in (4, 5)})
    monkeypatch.setattr(employees_repo, "active_ids_in_organisation", lambda db, ids, org: set())
    monkeypatch.setattr(workflows_repo, "live_documents", lambda db, ids, org: {})


def issues(document):
    parsed = WorkflowDocument.model_validate(document)
    return [(i.code.removeprefix("workflow_checks."), i.node_id, i.field)
            for i in checks.check(None, parsed, organisation_id=ORG, workflow_id=None)]


@pytest.mark.parametrize("key", ["leave_request", "corrective_action"])
def test_with_everything_chosen_it_can_be_published(rows, key):
    assert issues(filled(key, form=7, role=3, unit=4)) == []


def test_what_is_left_blank_is_reported_where_the_check_can_see_it(rows):
    reported = issues(template("leave_request").document)
    assert reported == [("form_missing", "start", "config.form_id"), ("role_missing", "hr", "config.approvers.0.role_id")]
    # the check can't see a null unit (it means "the requester's"), so `choose` is the only list of them
    listed = {(c.node_id, c.field) for c in template("leave_request").choose}
    assert {(node, field) for _, node, field in reported} < listed
    assert issues(template("corrective_action").document) == [("form_missing", "start", "config.form_id")]


def test_the_leave_form_needs_the_questions_the_rules_read(rows):
    document = filled("leave_request", form=7, role=3, unit=4)
    document["nodes"][0]["config"]["fields"]["working_days"] = {"working_days_between": [{"var": "q.nope"}, {"var": "q.end_date"}]}
    assert issues(document) == [("rule_unknown_question", "start", "config.fields.working_days")]


# --- the templates run by the real engine, task API and deadline job -----------------------


def tick(world):
    """One run of the deadline job."""
    with database.system_session() as db:
        due = deadlines.due(db)
    return deadlines.run(due)


def new_form(office, *keys, **types):
    """The form (id 7) as the leave template reads it: a date from, a date to."""
    office.form.fields = [
        FormField(id=i, key=key, question=key, type=types.get(key, "date"), order=i, is_required=False, score_weight=0.0)
        for i, key in enumerate(keys, 1)
    ]
    republish(office.form)


def visited(office):
    """The nodes it has been through, in order, once each (a step that waits is logged twice)."""
    return list(dict.fromkeys(office.steps()))


def leave(office, start, end, votes=(), *, then=()):
    """A leave request from employee 2 (manager 3, HR: 6 and 7 in unit 40),
    run through the engine. `votes`: (who, outcome) in the order they decide,
    each with a comment; returns the nodes it went through."""
    new_form(office, "start_date", "end_date")
    answers = {"1": start, "2": end} if end else {"1": start}
    office.respond(500).answers = answers
    office.publish(filled("leave_request", form=7, role=HR, unit=40))
    office.event()
    office.run()
    for who, outcome in votes:
        [mine] = inbox(office, who)
        assert decide(office, who, mine, outcome, comment="Not now", key=f"key-{who}-{outcome}").status_code == 200
        office.later(minutes=1)
        office.run()
    return visited(office)


MON, WED, THU = "2026-12-14", "2026-12-16", "2026-12-17"
APPROVE = [(3, "approved"), (6, "approved")]


def test_three_working_days_need_only_the_manager(office):
    leave(office, MON, WED, APPROVE[:1])
    assert office.instance.status == "completed" and office.instance.outcome == "approved"
    assert visited(office) == ["manager", "how_long", "mark_approved", "approved"]
    assert office.submissions[500].review_status == "approved"


@pytest.mark.parametrize("start, end", [(MON, THU), (THU, MON), (MON, None)], ids=["four days", "swapped dates", "no end date"])
def test_what_is_more_than_three_or_can_t_be_counted_goes_to_hr(office, start, end):
    steps = leave(office, start, end, APPROVE[:1])
    assert steps == ["manager", "how_long", "hr"] and office.instance.status == "waiting"
    [hr] = [t for t in tasks(office) if t.node_id == "hr"]
    assert (hr.status, hr.role_id, hr.unit_id) == ("open", HR, 40) and inbox(office, 6) == [hr.id]
    decide(office, 6, hr.id, "approved")
    office.later(minutes=1)
    office.run()
    assert visited(office) == ["manager", "how_long", "hr", "mark_approved", "approved"]
    assert office.instance.outcome == "approved" and office.submissions[500].review_status == "approved"


@pytest.mark.parametrize("votes, steps", [
    ([(3, "rejected")], ["manager", "mark_rejected", "rejected"]),
    ([(3, "approved"), (6, "rejected")], ["manager", "how_long", "hr", "mark_rejected", "rejected"]),
], ids=["at the manager", "at HR"])
def test_a_rejection_sets_the_review_status_without_the_comment(office, votes, steps):
    leave(office, MON, THU, votes)
    assert visited(office) == steps
    assert (office.instance.status, office.instance.outcome) == ("completed", "rejected")
    done = office.submissions[500]
    assert (done.review_status, done.review_reason) == ("rejected", None)
    assert "Not now" in [t.comment for t in tasks(office)]  # kept for those the workflow asks


# --- the corrective action starts for low scores of people --------------------------------


@pytest.fixture
def response(monkeypatch):
    form = make_form(published=False, type="questionnaire", sections=None, settings={})
    form.fields = [FormField(id=1, key="rating", question="rating", type="rating", order=1, is_required=False, score_weight=0.0)]
    republish(form)
    submission = make_submission(
        form, status="submitted", answers={}, score=40.0, scores={"scored": True, "pending": []},
        employee=Employee(id=2, organisation_id=ORG, unit_id=40, role_id=6, username="e", first_name="E", last_name="E", email="e@x.io"),
        subject_employee_id=9, subject_unit_id=40,
    )
    live = [(
        Workflow(id=1, organisation_id=ORG, name="W", status="live", draft={}),
        WorkflowVersion(id=100, workflow_id=1, number=1, document=filled("corrective_action", form=7)),
    )]
    monkeypatch.setattr(units_repo, "get_unit", lambda db, uid: Unit(id=40, organisation_id=ORG, name="U", type="department"))
    monkeypatch.setattr(results_repo, "unit_of_values", lambda db, sid: 40)
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: submission)
    monkeypatch.setattr(workflows_repo, "live_versions", lambda db, org: live if org == ORG else [])
    from modules.calendars import repository as calendars_repo
    monkeypatch.setattr(calendars_repo, "get", lambda db, organisation_id: None)
    monkeypatch.setattr(calendars_repo, "get_for_unit", lambda db, organisation_id, unit_id: None)
    return submission


def starts(event_type="submission.graded", organisation_id=ORG):
    event = OutboxEvent(id=1, event_type=event_type, aggregate_type="submission", aggregate_id=500,
                        organisation_id=organisation_id, payload={"submission_id": 500, "form_id": 7})
    return [m.workflow.id for m in triggers.matching(None, event)]


@pytest.mark.parametrize("score, expected", [(40.0, [1]), (59.9, [1]), (60.0, []), (95.0, []), (None, [])])
def test_only_a_score_below_sixty_starts_it(response, score, expected):
    response.score = score
    assert starts() == expected


def test_a_score_that_means_nothing_yet_never_starts_it(response):
    response.score = 0
    response.scores = {"scored": False}  # an unscored form stores 0
    assert starts() == []
    response.scores = {"scored": True, "pending": [3]}  # still waits for a grader
    assert starts() == []


def test_a_response_about_nobody_is_passed_over(response):
    response.subject_employee_id = None
    # a branch alone, or nothing, is not an employee
    assert starts() == []
    response.subject_unit_id = None
    assert starts() == []
    response.subject_employee_id = 9
    assert starts() == [1]


def test_it_starts_for_nothing_but_a_graded_response_of_its_own_organisation(response):
    assert starts("submission.submitted") == []
    assert starts(organisation_id=ORG + 1) == []


@pytest.fixture
def rated(office):
    """Employee 11 heads unit 41 and is rated. Their manager is 12, whose
    manager is 13. A response about them, first graded 40, from employee 2."""
    office.units[41] = Unit(id=41, organisation_id=ORG, name="Rated", type="department", head_employee_id=11)
    person(office, 11, unit=41, manager_id=12)
    person(office, 12, unit=40, manager_id=13)
    person(office, 13, unit=40)
    new_form(office, "rating", rating="rating")
    about = office.respond(500)
    about.answers = {}
    about.subject_employee_id, about.subject_unit_id = 11, 41
    about.score, about.scores = 40.0, {"scored": True, "pending": []}
    office.publish(filled("corrective_action", form=7))
    office.event("submission.graded")
    office.run()
    return office


def told(office, who):
    return [m.template.removeprefix("workflow.") for m in office.told if m.recipient_id == who]


def test_the_corrective_task_goes_to_the_subject_s_manager(rated):
    [task] = tasks(rated)
    assert (task.node_id, task.kind, task.assignee_id, task.status) == ("follow_up", "task", 12, "open")
    assert inbox(rated, 12) == [task.id] and inbox(rated, 11) == []


def test_the_rated_employee_who_heads_their_unit_never_gets_the_task_nor_a_message(rated):
    [task] = tasks(rated)
    rated.later(days=10)
    assert tick(rated)["overdue"] == 1
    [after] = tasks(rated)
    # it stays with the manager, who is not told they are late: the manager above is
    assert (after.assignee_id, after.status) == (12, "open")
    assert told(rated, 13) == ["escalated"]
    assert told(rated, 11) == [] and inbox(rated, 11) == []
    refused(call(rated, 11, "GET", f"/{task.id}"), 404, "not_found")
    refused(decide(rated, 11, task.id), 404, "not_found")
    assert call(rated, 12, "GET", f"/{task.id}").status_code == 200


def test_without_a_second_level_those_asked_are_told_instead(rated):
    rated.people[12].manager_id = None
    rated.later(days=10)
    tick(rated)
    [after] = tasks(rated)
    assert after.assignee_id == 12 and told(rated, 13) == [] and told(rated, 11) == []
    assert "overdue" in told(rated, 12)


def test_the_filter_is_written_the_way_the_rule_editor_writes_groups():
    start = template("corrective_action").document["nodes"][0]["config"]
    [group] = start["filter"]["and"]
    assert list(group) == ["and"] and group["and"][0] == {"<": [{"var": "submission.score"}, 60]}
    assert group["and"][1] == {"not": {"empty": {"var": "subject.id"}}}


def test_both_rules_are_grouped_as_the_rule_editor_writes_them():
    how_long = next(n for n in template("leave_request").document["nodes"] if n["id"] == "how_long")
    rules = [how_long["config"]["branches"][0]["when"], template("corrective_action").document["nodes"][0]["config"]["filter"]]
    for rule in rules:
        [group] = rule["and"]
        assert list(rule) == ["and"] and list(group) == ["and"] and group["and"]
    days = {"var": "fields.working_days"}
    assert rules[0]["and"][0]["and"] == [{">=": [days, 1]}, {"<=": [days, 3]}]


# --- the endpoint ------------------------------------------------------------------------


def test_the_endpoint_needs_workflows_read(client):
    assert client.get("/workflows/templates").status_code == 401
    assert client.get("/workflows/templates", headers=OTHERS).status_code == 403
    res = client.get("/workflows/templates", headers=READ)
    assert res.status_code == 200
    body = res.json()
    assert [t["key"] for t in body] == [
        "leave_request", "corrective_action", "complaint", "expense", "hiring", "onboarding"]
    assert set(body[0]) == {"key", "name", "description", "document", "choose"}
    assert body[0]["choose"][0] == {"node_id": "start", "field": "config.form_id", "kind": "form"}
    WorkflowDocument.model_validate(body[1]["document"])


def test_the_endpoint_answers_in_the_callers_language(client):
    en = client.get("/workflows/templates", headers=READ).json()
    ar = client.get("/workflows/templates", headers={**READ, "Accept-Language": "ar"}).json()
    assert en[0]["name"] == "Leave request" and ar[0]["name"] != en[0]["name"]


# --- the time to a decision on dashboards ------------------------------------------------------

FIELDS = {f.name: f for f in SHARED}


def sql_of(**parts):
    query = Query.model_validate({"source": {"type": "form", "form_id": 7}, "measures": [
        {"name": "hours", "agg": "avg", "field": "decision_hours"}], **parts})
    compiled = compile_query(query, FIELDS, Scope(ORG, 7, timezone="Africa/Cairo")).compile(dialect=PG)
    return " ".join(str(compiled).split()), compiled.params


def test_the_time_to_a_decision_is_clock_hours_since_it_was_sent():
    sql, params = sql_of()
    assert "avg(x.m0) AS m0" in sql
    sent = "coalesce(submissions.submitted_at, submissions.started_at)"
    assert f"EXTRACT(epoch FROM submissions.reviewed_at - {sent}) / CAST(" in sql
    # only a decision counts, and not one that would be negative
    assert "submissions.review_status IN (" in sql and f"submissions.reviewed_at >= {sent}" in sql
    assert params["review_status_1"] == ["approved", "rejected"] and 3600.0 in params.values()
    assert {v for k, v in params.items() if k.startswith("organisation_id")} == {ORG}


def test_the_time_to_a_decision_is_a_measure_only():
    field = FIELDS["decision_hours"]
    assert (field.type, field.dimension, field.measure) == ("number", False, True)
    with pytest.raises(AppError) as error:
        sql_of(dimensions=[{"field": "decision_hours"}])
    assert (error.value.code, error.value.params) == ("dashboards.not_a_dimension", {"path": "query.dimensions[0]"})
    # nor can a filter compare it with a text
    with pytest.raises(AppError):
        sql_of(filters={"==": [{"var": "decision_hours"}, "soon"]})


@pytest.fixture
def shop(monkeypatch):
    """The dashboards tests' world, under a name of its own: `world` is the engine's here."""
    world = dashboards_tests.world._get_wrapped_function()(monkeypatch)
    # its responses are from unit 31, which is no branch
    options = FilterOptions(units=[FilterOption(id=31, name="U")], branches=[], employees=[])
    monkeypatch.setattr(results_service, "filter_options", lambda db, *, employee, form_id: options)
    return world


@pytest.fixture
def decided(monkeypatch, shop):
    """Whether any response has a decision: the answer to the query that asks."""
    answer = {"count": 0}

    def run_chart(db, statement, *, timeout_ms):
        compiled = statement.compile(dialect=PG)
        shop.statements.append(compiled)
        # the one query with no dimension is the one that asks about decisions
        if " AS d0" not in str(compiled):
            return [{"m0": answer["count"]}]
        return [{"d0": 31, "d1": None, "m0": 4}]

    monkeypatch.setattr(dashboards_repository, "run_chart", run_chart)
    return answer


def titles(client, headers, **more):
    res = client.get("/dashboards/ready-made/7", headers={**headers, **more}).json()
    return [w["chart"]["title"] for w in res["definition"]["widgets"]]


def test_the_ready_made_dashboard_shows_the_time_once_something_was_decided(client, shop, decided):
    decided["count"] = 0
    assert "Average time to a decision (hours)" not in titles(client, REVIEWER)
    decided["count"] = 3
    shown = titles(client, REVIEWER)
    # after the responses and score KPIs, before the chart over time
    assert shown[:2] == ["Number of responses", "Average time to a decision (hours)"]
    assert titles(client, REVIEWER, **{"Accept-Language": "ar"})[1] == "متوسط الوقت حتى القرار (بالساعات)"
    asked = [s for s in shop.statements if " AS d0" not in str(s)]
    # asked within the caller's own units, like the rest
    assert asked and all([31, 32] in s.params.values() for s in asked)


def test_a_caller_without_units_asks_nothing_about_decisions(client, shop, decided):
    from tests.test_dashboards_e38 import who
    nobody = who(91, "dashboards:read", "submissions:read")
    assert "Average time to a decision (hours)" not in titles(client, nobody)
    assert not [s for s in shop.statements if " AS d0" not in str(s)]


NEW_TEMPLATES = ["complaint", "expense", "hiring", "onboarding"]


@pytest.mark.parametrize("locale", ["en", "ar"])
@pytest.mark.parametrize("key", NEW_TEMPLATES)
def test_a_new_template_can_be_published_once_chosen(rows, key, locale):
    one = template(key, locale)
    document = one.document
    assert WorkflowDocument.model_validate(document).to_json() == document
    for c in one.choose:
        assert at(document, f"{c.node_id}:{c.field}") == (True, None), c
        *path, last = c.field.split(".")
        spot = next(n for n in document["nodes"] if n["id"] == c.node_id)
        for part in path:
            spot = spot[int(part)] if isinstance(spot, list) else spot[part]
        spot[last] = {"form": 7, "role": 3, "unit": 4}[c.kind]
    assert issues(document) == []

