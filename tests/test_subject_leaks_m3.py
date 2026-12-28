"""The person a response is about must not be found out by others, nor told by
the app that there is one (the second look at M3_FINDINGS.md C3): by giving a
task away, in the run's log, in the lists, by a message or by a task they
already hold. Each as an attack, on a named and on an anonymous response. On
the SQLite of workflow_world.py."""

import json

import pytest

from modules.submissions import service as submissions
from tests.test_sender_leaks_e37 import desk, events, history, names_in, sql, views  # noqa: F401  (desk is a fixture)
from tests.test_task_files_e37 import desk as files_desk, opens  # noqa: F401  (a fixture)
from tests.test_workflow_deadlines_e36 import (
    HEAD, anonymous, did, entry, said, tick, within,
)
from tests.test_workflow_fixes_m3 import about, on
from tests.test_workflow_tasks_e35 import (  # noqa: F401  (office is a fixture)
    A, HOLDS_HR, KEY, approval, asks, call, decide, failure, inbox, make_anonymous, office, reassign, refused,
    signed, someone, start, tasks, world,
)
from tests.workflow_world import ORG, node, straight, tell

SENDER, SUBJECT = 2, 6
READ, PUBLISH = "workflows:read", "workflows:publish"
KINDS = pytest.mark.parametrize("hidden", [False, True], ids=["named", "anonymous"])


def keyed(world, sender=SENDER):  # noqa: F811
    """Sent anonymously from the start: only the keyed stand-in is stored."""
    anonymous(world, sender)
    sql(world, "UPDATE submissions SET user_id = NULL")


def asked(world, *rules, hidden=False, **config):  # noqa: F811
    """An approval by these people of a response, sent anonymously if `hidden`."""
    if hidden:
        keyed(world)
    return start(world, asks(approval(*rules, **config)))


# --- 1: giving a task away ---------------------------------------------------------------


@KINDS
def test_whoever_is_asked_for_the_answer_is_the_same(office, hidden):  # noqa: F811
    """Trying everybody: one refusal unlike the others would be the subject."""
    asked(office, someone(4), hidden=hidden)
    about(office, SUBJECT)
    answers = [reassign(office, 1, who) for who in (SUBJECT, 7, 3, 4, SENDER, 5, 90, 777, 8)]
    for answer in answers:
        refused(answer, 409, "not_reassignable")
    assert len({a.text for a in answers}) == 1
    assert tasks(office)[0].assignee_id == 4 and office.log("workflow.task_reassigned") == []
    assert call(office, 8, "GET", "/1", None, READ, PUBLISH).json()["can_reassign"] is False


@KINDS
def test_who_may_review_it_is_still_told_and_can(office, hidden):  # noqa: F811
    asked(office, someone(4), hidden=hidden)
    about(office, SUBJECT)
    office.form.created_by = 8
    assert call(office, 8, "GET", "/1", None, READ, PUBLISH).json()["can_reassign"] is True
    refused(reassign(office, 1, SUBJECT), 422, "assignee_is_subject")
    assert reassign(office, 1, 7).status_code == 200 and tasks(office)[0].assignee_id == 7


@pytest.mark.parametrize("mode, hidden, status", [
    ("optional", True, 409), ("off", True, 200), ("optional", False, 200),
])
def test_an_anonymous_response_does_not_say_whether_somebody_was_named(office, mode, hidden, status):  # noqa: F811
    """Where the form leaves it to the sender, one about nobody is refused as
    one about somebody is. A named one's sender is no secret, nor what they chose to say."""
    office.form.settings = {"subject": {"employee": mode}}
    asked(office, someone(4), hidden=hidden)
    office.form.settings = {**office.form.settings, "subject": {"employee": mode}}
    answer = reassign(office, 1, 7)
    assert answer.status_code == status, answer.text
    if status == 409:
        about(office, SUBJECT)
        assert reassign(office, 1, 7).json() == answer.json()


# --- 2: why somebody wasn't asked ------------------------------------------------------------


def told_why(world):  # noqa: F811
    return [e for page in (events(world), history(world), history(world, (READ,))) for e in page
            if {"missing", "reason"} & set(e["data"] or {})]


@pytest.mark.parametrize("subject, rules, code", [
    (SUBJECT, [someone(SUBJECT), someone(4)], "about_them"), (None, [someone(5), someone(4)], "inactive"),
    (SUBJECT, [someone(SUBJECT)], "about_them"), (None, [someone(5)], "inactive"),
])
def test_the_log_says_nothing_of_why_nobody_was_asked(desk, subject, rules, code):  # noqa: F811
    if subject:
        about(desk, subject)
    start(desk, asks(approval(*rules)))
    assert code in str([e.data for e in desk.log()])  # it is kept
    assert told_why(desk) == [] and "about_them" not in str([events(desk), history(desk)])
    desk.readable = {500}
    assert told_why(desk)
    make_anonymous(desk)
    assert told_why(desk) == []


@pytest.mark.parametrize("subject", [3, None])
def test_nor_why_a_deadline_could_not_give_it_to_the_head(desk, subject):  # noqa: F811
    """Without a head to take it, or with one it is about: the same entry."""
    if subject:
        about(desk, subject)
    else:
        desk.units[40].head_employee_id = None
    asked(desk, someone(4), deadline=within(escalation=HEAD, remind=None))
    desk.later(hours=9)
    assert tick(desk) == did(overdue=1)
    assert entry(desk, "deadline_passed")["reason"] == ("about_them" if subject else "no_head")
    [passed] = [e for e in history(desk) if e["action"] == "workflow.deadline_passed"]
    assert set(passed["data"]) == {"source", "workflow_id", "version", "submission_id", "node", "due_at", "tasks",
                                   "escalation", "recipients", "in_app", "deliveries"}
    assert told_why(desk) == []


# --- 3: who it is about looks for it ----------------------------------------------------------------


def looks(world, who=SUBJECT, permissions=(READ, "audit:read", PUBLISH), **claims):  # noqa: F811
    """Everything they are told of the run: the lists with their counts, the task, its history, the log."""
    from tests.conftest import employee_token
    p = world.people[who]
    headers = employee_token(id=who, organisation_id=ORG, role_id=p.role_id, unit_id=p.unit_id, permissions=permissions,
                             **claims)

    def get(path):
        return world.client.get(path, headers=headers)

    lists = [get(f"/workflow-tasks?scope=all&status={status}").json() for status in ("open", "done")]
    log = [e for query in ("", "?entity_type=workflow_instance", "?actor_id=4", "?entity_id=500&entity_type=submission")
           for e in get(f"/audit/events{query}").json()["items"]]
    return {
        "listed": [t["id"] for page in lists for t in page["items"]], "total": sum(page["total"] for page in lists),
        "one": (get("/workflow-tasks/1").status_code, get("/workflow-tasks/1").json().get("error")),
        "past": get("/workflow-tasks/1/history").status_code,
        "run": (get("/audit/records/workflow_instance/1").status_code,
                get("/audit/records/workflow_instance/1").json().get("error")),
        "log": len(log),
        "moved": world.client.post("/workflow-tasks/1/reassign", json={"employee_id": 7}, headers=headers).json().get("error"),
    }


NOTHING = {
    "listed": [], "total": 0, "one": (404, "workflow_tasks.not_found"), "past": 404,
    "run": (404, "workflows.instance_not_found"), "log": 0, "moved": "workflow_tasks.not_found",
}


@KINDS
def test_who_it_is_about_is_not_told_that_it_exists(desk, hidden):  # noqa: F811
    asked(desk, someone(4), someone(3), mode="all", hidden=hidden)
    decide(desk, 4, 1)
    everything = looks(desk)
    assert everything["total"] == 2 and everything["one"][0] == everything["run"][0] == 200 and everything["log"]
    about(desk, SUBJECT)
    assert looks(desk) == NOTHING
    # as one who asks for what isn't there
    missing = call(desk, SUBJECT, "GET", "/999", None, READ)
    assert call(desk, SUBJECT, "GET", "/1", None, READ).json() == missing.json()
    # anybody else as before
    other = looks(desk, 7)
    assert (other["total"], other["one"][0], other["run"][0], other["log"]) == (2, 200, 200, everything["log"])


def test_a_full_page_of_the_log_is_no_shorter_for_them(desk):  # noqa: F811
    """A gap in a page would tell of what was left out."""
    about(desk, SUBJECT)
    asked(desk, someone(4))
    desk.respond(501)
    desk.event(id=78, submission=501)
    on(desk)
    sql(desk, "UPDATE submissions SET subject_employee_id = NULL WHERE id = 501")
    answer = desk.client.get("/audit/events?limit=1", headers=signed(desk, SUBJECT, READ, "audit:read")).json()
    assert [e["data"]["submission_id"] for e in answer["items"]] == [501]
    every = events(desk, "?limit=100", who=SUBJECT)
    assert every and {e["data"]["submission_id"] for e in every} == {501}


@pytest.mark.parametrize("why", ["sent it", "an admin", "made the form", "reviews its unit"])
def test_who_may_know_of_it_still_does(desk, why):  # noqa: F811
    asked(desk, someone(4))
    who = SENDER if why == "sent it" else SUBJECT
    about(desk, who)
    permissions, claims = [READ, "audit:read"], {}
    if why == "an admin":
        claims["is_admin"] = True
    if why == "made the form":
        desk.form.created_by = who
        sql(desk, f"UPDATE forms SET created_by = {who}")
    if why == "reviews its unit":
        permissions.append("submissions:read")
        for statement in (
            "ALTER TABLE submissions ADD COLUMN subject_unit_id INTEGER", "CREATE TABLE submission_values (submission_id, unit_id)",
            "CREATE TABLE employees (id, unit_id)", "INSERT INTO submission_values VALUES (500, 40)",
        ):
            sql(desk, statement)
    seen = looks(desk, who, permissions, **claims)
    assert (seen["listed"], seen["total"], seen["one"][0], seen["past"], seen["run"][0]) == ([1], 1, 200, 200, 200)
    assert seen["log"]
    if why == "reviews its unit":  # which is another one
        sql(desk, "UPDATE submission_values SET unit_id = 50")
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("modules.results.repository.unit_of_values", lambda db, sid: 50)
            seen = looks(desk, who, permissions)
        assert {**seen, "moved": None} == {**NOTHING, "moved": None}


def test_the_subject_s_queries_keep_to_the_organisation():
    from modules.auth.dto import EmployeePrincipal
    from sqlalchemy.dialects import postgresql

    def written(**claims):
        me = EmployeePrincipal(id=6, jti="", organisation_id=ORG, unit_id=40, **claims)
        found = submissions.kept_from_subject(me)
        return found if found is None else " ".join(str(found.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})).split())

    assert written(is_admin=True) is None
    for sql_ in (written(), written(permissions=["submissions:read"])):
        assert sql_.count("submissions.organisation_id = 10 AND submissions.subject_employee_id = 6") == 2
        assert "submissions.user_id IS DISTINCT FROM 6" in sql_ and "forms.created_by = 6" in sql_
    assert "coalesce(submissions.subject_unit_id" in written(permissions=["submissions:read"])
    assert "coalesce" not in written()


# --- 5: messages ----------------------------------------------------------------------------------------


def told(world, **config):  # noqa: F811
    """Whom an escalation of an approval that waits for 4 tells."""
    asked(world, someone(4), hidden=config.pop("hidden", False),
          deadline=within(escalation={"kind": "notify", **config}, remind=None))
    before = len(world.told)
    world.later(hours=9)
    assert tick(world) == did(overdue=1)
    return [(who, which) for who, which, _ in said(world, since=before)]


HR_HERE = {**HOLDS_HR, "unit_id": 40}


@KINDS
def test_an_escalation_does_not_tell_who_it_is_about(office, hidden):  # noqa: F811
    about(office, SUBJECT)
    assert told(office, recipients=[HR_HERE], hidden=hidden) == [(7, "escalated")]


@KINDS
def test_with_nobody_left_it_is_as_when_nobody_was_found(office, hidden):  # noqa: F811
    about(office, 3)
    # the head of the unit is who it is about: those who were asked hear of it instead
    assert told(office, recipients=[{"kind": "unit_head", "unit_id": 40}], hidden=hidden) == [(4, "overdue")]
    assert entry(office, "deadline_passed")["reason"] == "nobody_found"


@pytest.mark.parametrize("rule, who", [(someone(SUBJECT), SUBJECT), ({"kind": "requester"}, SENDER)])
def test_named_on_purpose_they_are_told(office, rule, who):  # noqa: F811
    about(office, who)
    assert told(office, recipients=[rule]) == [(who, "escalated")]


@KINDS
def test_nor_does_a_message_step(office, hidden):  # noqa: F811
    about(office, SUBJECT)
    if hidden:
        keyed(office)
    start(office, straight(tell(HR_HERE), tell({"kind": "unit_head", "unit_id": 40}, id="head")))
    assert [m.recipient_id for m in office.told] == [7, 3]
    about(office, 3)
    office.publish(straight(tell({"kind": "unit_head", "unit_id": 40})), id=2)
    office.event(id=78)
    on(office)
    [last] = [r.data for r in office.log("workflow.step") if r.entity_id == 2 and r.data["node"] == "tell"]
    assert last["recipients"] == 0 and len(office.told) == 2


# --- 7: a task they already hold -------------------------------------------------------------------------------


@KINDS
@pytest.mark.parametrize("held", ["by name", "claimed", "decided"])
def test_a_task_they_hold_is_not_theirs_any_more(office, held, hidden):  # noqa: F811
    asked(office, someone(SUBJECT) if held == "by name" else HR_HERE, someone(4), mode="any", hidden=hidden)
    if held == "claimed":
        assert call(office, SUBJECT, "POST", "/1/claim").status_code == 200
    if held == "decided":
        assert decide(office, SUBJECT, 1).status_code == 200
    about(office, SUBJECT)  # as if it had been so all along, before nobody was asked about themselves
    for query in ("", "?status=done"):
        page = call(office, SUBJECT, "GET", query).json()
        assert (page["items"], page["total"]) == ([], 0)
    for method, path, body in (("GET", "", None), ("GET", "/history", None), ("POST", "/claim", None),
                               ("POST", "/decide", {"outcome": A, "decision_key": KEY})):
        refused(call(office, SUBJECT, method, f"/1{path}", body), 404, "not_found")
    if held == "decided":
        return
    # an admin sees it and gives it to somebody else
    office.form.created_by = 8
    assert call(office, 8, "GET", "/1", None, READ).status_code == 200
    assert reassign(office, 1, 7).status_code == 200 and decide(office, 7, 1).status_code == 200


def test_nor_when_they_may_review_the_form(office):  # noqa: F811
    asked(office, someone(SUBJECT))
    about(office, SUBJECT)
    office.form.created_by = SUBJECT
    sql(office, f"UPDATE forms SET created_by = {SUBJECT}")
    read = call(office, SUBJECT, "GET", "/1", None, READ).json()
    assert (read["can_decide"], read["request"], read["why"]["conditions"]) == (False, None, [])
    refused(decide(office, SUBJECT, 1), 404, "not_found")
    assert inbox(office, SUBJECT) == [] and inbox(office, SUBJECT, "?scope=all", READ) == [1]


def test_the_files_neither(files_desk):  # noqa: F811
    start(files_desk, asks(approval()))
    assert opens(files_desk, 3)
    about(files_desk, 3)
    assert not opens(files_desk, 3)


@KINDS
def test_nobody_reminds_them_of_it(office, hidden):  # noqa: F811
    asked(office, someone(SUBJECT), hidden=hidden, deadline=within())
    about(office, SUBJECT)
    before = len(office.told)
    for _ in range(2):
        office.later(hours=7)
        tick(office)
    assert tasks(office)[0].overdue_at is not None and len(office.told) == before


@KINDS
def test_when_their_turn_comes_the_step_fails_and_says_why(desk, hidden):  # noqa: F811
    asked(desk, someone(4), someone(SUBJECT), mode="sequential", hidden=hidden)
    about(desk, SUBJECT)
    decide(desk, 4, 1)
    on(desk)
    assert desk.instance.error == "no_approver" and failure(desk)["missing"] == [{"rule": 1, "reason": "about_them"}]
    assert (SUBJECT, "approval", "/tasks/2") not in said(desk) and told_why(desk) == []


def test_before_their_turn_it_can_be_given_to_somebody_else(office):  # noqa: F811
    asked(office, someone(4), someone(SUBJECT), mode="sequential")
    about(office, SUBJECT)
    office.form.created_by = 8
    assert reassign(office, 2, 7).status_code == 200
    decide(office, 4, 1)
    on(office)
    assert inbox(office, 7) == [2]


def test_what_a_sender_is_asked_about_themselves_stays_theirs(office):  # noqa: F811
    about(office, SENDER)
    start(office, straight(node("ask", "task", assignees=[{"kind": "requester"}])))
    assert inbox(office, SENDER) == [1] and said(office) == [(SENDER, "task", "/tasks/1")]
    assert decide(office, SENDER, 1, "done").status_code == 200 and inbox(office, SENDER, "?status=done") == [1]


# --- 8: escalated before it was noted --------------------------------------------------------------------------------


@pytest.mark.parametrize("rule", [someone(4), {"kind": "manager", "levels": 2}])
def test_an_old_escalation_names_nobody_either(desk, rule):  # noqa: F811
    [task] = asked(desk, rule, deadline=within(escalation=HEAD))
    desk.later(hours=9)
    assert tick(desk) == did(overdue=1)
    sql(desk, "UPDATE workflow_tasks SET trace = json_remove(trace, '$.escalated')")
    assert "escalated" not in tasks(desk)[0].trace and tasks(desk)[0].trace["reassigned"][-1]["by"] is None
    decide(desk, 3, task.id)
    assert 3 in names_in(views(desk, task)) and events(desk, "?actor_id=3") != []
    make_anonymous(desk)
    assert names_in(views(desk, task)) == set() and "P3" not in str(views(desk, task))
    for items in (events(desk), history(desk)):
        [found] = [e for e in items if e["action"] == "workflow.task_decided"]
        assert (found["actor_id"], found["ip"], found["correlation_id"]) == (None, None, None)
    assert events(desk, "?actor_id=3") == []


def test_one_an_admin_gave_on_afterwards_keeps_its_name(desk):  # noqa: F811
    [task] = asked(desk, someone(4), deadline=within(escalation=HEAD))
    desk.later(hours=9)
    tick(desk)
    assert reassign(desk, task.id, 7).status_code == 200 and decide(desk, 7, task.id).status_code == 200
    make_anonymous(desk)
    assert names_in(views(desk, task)) == {7} and [e["actor_id"] for e in events(desk, "?actor_id=7")] == [7]


def test_the_last_move_is_read_as_postgres_does():
    from tests.rows import jsonb_extract_path_text as extract
    moves = json.dumps({"reassigned": [{"by": None}, {"by": 8}]})
    assert (extract(moves, "reassigned", "-1", "by"), extract(moves, "reassigned", "0", "by")) == ("8", None)
    assert extract("{}", "reassigned", "-1", "by") is None and extract('{"reassigned": []}', "reassigned", "-1", "by") is None
