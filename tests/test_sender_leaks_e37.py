"""E3.7, found in the leak review: who sent a response must not be worked out
once its form is anonymous, and a task isn't a way to read a response one may
not read. Over HTTP, on the SQLite of workflow_world.py."""

import json
from datetime import timezone

import pytest
from sqlalchemy.dialects import postgresql

import db as database
from modules.audit import access
from modules.audit import repository as audit_repo
from modules.audit.model import AuditEvent
from modules.forms.model import FormField
from modules.lookup_lists import repository as lists_repo
from modules.lookup_lists.model import LookupList
from modules.workflow_tasks.model import WorkflowTask
from modules.workflows import approvals
from tests.conftest import employee_token, republish
from tests.test_workflow_tasks_e35 import (  # noqa: F401  (office is a fixture)
    HOLDS_HR, KEY, R, approval, asks, call, decide, inbox, make_anonymous, office, reassign, refused, returned, signed, someone,
    start, tasks, world,
)
from tests.workflow_world import ORG, OTHER, SECRET, document, node

SENDER = 2
PUBLISH = "workflows:publish"


def sql(world, statement):  # noqa: F811
    with world.engine.begin() as connection:
        connection.exec_driver_sql(statement)


# --- giving a task to oneself -------------------------------------------------------


def to_self(world, task, who=8, *permissions, **claims):  # noqa: F811
    p = world.people[who]
    headers = employee_token(id=who, organisation_id=p.organisation_id, role_id=p.role_id, unit_id=p.unit_id,
                             permissions=(PUBLISH, *permissions), **claims)
    return world.client.post(f"/workflow-tasks/{task.id}/reassign", json={"employee_id": who}, headers=headers)


def test_who_may_not_read_a_response_cannot_give_themselves_its_task(office):  # noqa: F811
    [task] = start(office, asks(approval()))
    refused(to_self(office, task), 403, "reassign_to_self")
    refused(to_self(office, task, 8, "workflows:read", "workflows:update"), 403, "reassign_to_self")
    # a reviewer, but of another unit
    refused(to_self(office, task, 8, "submissions:read"), 403, "reassign_to_self")
    assert tasks(office)[0].assignee_id == 3
    refused(call(office, 8, "GET", f"/{task.id}"), 404, "not_found")
    # to somebody else as before
    assert reassign(office, task.id, 4).status_code == 200


@pytest.mark.parametrize("why", ["reviewer of the unit", "the form's author", "admin"])
def test_who_reads_the_response_anyway_can(office, why):  # noqa: F811
    [task] = start(office, asks(approval()))
    office.people[8].unit_id = 40 if why == "reviewer of the unit" else 50
    if why == "the form's author":
        office.form.created_by = 8
    permissions = ["submissions:read"] if why == "reviewer of the unit" else []
    assert to_self(office, task, 8, *permissions, is_admin=why == "admin").status_code == 200
    assert tasks(office)[0].assignee_id == 8


def test_a_task_that_is_theirs_already_changes_nothing(office):  # noqa: F811
    [task] = start(office, asks(approval()))
    assert to_self(office, task, 3).status_code == 200
    assert tasks(office)[0].trace == task.trace and office.log("workflow.task_reassigned") == []


def test_without_a_response_to_judge_by_only_an_admin_can(office):  # noqa: F811
    [task] = start(office, asks(approval()))
    office.submissions.clear()  # not there, or not the organisation's
    for permissions in ((), ("submissions:read",)):
        refused(to_self(office, task, 8, *permissions), 403, "reassign_to_self")


# --- why it was routed here ---------------------------------------------------------


def by_unit(rule):
    """A condition that reads the sender's own unit, then an approval."""
    return document(
        node("c", "condition", branches=[{"id": "eng", "label": "Engineering", "when": {
            "==": [{"var": "requester.unit"}, 40]}}]),
        approval(rule), node("ok", "end", outcome="approved"), node("no", "end", outcome="rejected"),
        links=[("t", "next", "c"), ("c", "eng", "ask"), ("c", "default", "ok"), ("ask", "approved", "ok"),
               ("ask", "rejected", "no")],
    )


@pytest.mark.parametrize("rule, who", [
    ({"kind": "manager"}, 3), ({"kind": "manager", "levels": 2}, 4), ({"kind": "unit_head"}, 3), (HOLDS_HR, 6),
])
def test_why_says_nothing_about_a_sender_who_is_anonymous_now(office, rule, who):  # noqa: F811
    [task] = start(office, by_unit(rule))
    before = call(office, who, "GET", f"/{task.id}").json()["why"]
    assert before["rule"] == rule["kind"] and before["conditions"][0]["branch"] == "Engineering"
    make_anonymous(office)
    empty = {"rule": None, "of": None, "levels": None, "path": [], "role": None, "unit": None, "conditions": [],
             "reassigned": []}
    for reader, permissions in ((who, ()), (8, ("workflows:read",))):
        answer = call(office, reader, "GET", f"/{task.id}", None, *permissions)
        assert answer.json()["why"] == empty and "Engineering" not in answer.text


def test_a_named_person_is_still_why_but_the_conditions_are_not_told(office):  # noqa: F811
    [task] = start(office, by_unit(someone(3)))
    make_anonymous(office)
    why = call(office, 3, "GET", f"/{task.id}").json()["why"]
    assert (why["rule"], why["conditions"]) == ("employee", [])


def test_a_move_doesn_t_say_who_it_was_for_at_first(office):  # noqa: F811
    [task] = start(office, by_unit({"kind": "manager", "levels": 2}))
    with database.SystemSession() as db:  # the deadline gave it to the head of the sender's unit
        approvals.give(db.get(WorkflowTask, task.id), 3, by=None)
        db.commit()
    assert reassign(office, task.id, 6).status_code == 200
    moves = call(office, 6, "GET", f"/{task.id}").json()["why"]["reassigned"]
    assert [m["to_employee"]["id"] for m in moves] == [3, 6]
    make_anonymous(office)
    moves = call(office, 6, "GET", f"/{task.id}").json()["why"]["reassigned"]
    # only that an admin gave it to them
    assert [(m["from_employee"], m["to_employee"]["id"], m["by"]["id"]) for m in moves] == [(None, 6, 8)]


# --- a task that is the sender's own --------------------------------------------------

THEIRS = {"kind": "requester"}


def errand(*rules):
    """A step that whoever sent the response does themselves."""
    return document(
        node("ask", "task", assignees=list(rules)), node("ok", "end"), links=[("t", "next", "ask"), ("ask", "next", "ok")],
    )


def views(world, task, who=8, *permissions):  # noqa: F811
    """Everything a reader is told of a task: itself, its place in the list, and in the history."""
    permissions = permissions or ("workflows:read", PUBLISH)
    one = call(world, who, "GET", f"/{task.id}", None, *permissions).json()
    [listed] = [t for status in ("open", "done")
                for t in call(world, who, "GET", f"?scope=all&status={status}", None, *permissions).json()["items"]
                if t["id"] == task.id]
    [entry] = [h for h in call(world, who, "GET", f"/{task.id}/history", None, *permissions).json() if h["task_id"] == task.id]
    return one, listed, entry


def names_in(views):
    return {r["id"] for v in views for r in (v["assignee"], v.get("decided_by"), v.get("requester")) if r is not None}


def test_the_senders_own_task_doesn_t_name_them(office):  # noqa: F811
    [task] = start(office, errand(THEIRS))
    assert names_in(views(office, task)) == {SENDER}
    make_anonymous(office)
    assert names_in(views(office, task)) == set() and "P2" not in str(views(office, task))
    # they themselves still see that it is theirs
    assert inbox(office, SENDER) == [task.id]
    assert call(office, SENDER, "GET", f"/{task.id}").json()["assignee"]["id"] == SENDER
    assert decide(office, SENDER, task.id, "done").json()["assignee"]["id"] == SENDER
    assert names_in(views(office, task)) == set()


def test_a_returned_response_names_only_its_sender_to_themselves(office):  # noqa: F811
    task = returned(office)
    make_anonymous(office)
    assert names_in(views(office, task)) == set()
    assert call(office, SENDER, "GET", f"/{task.id}").json()["assignee"]["id"] == SENDER


@pytest.mark.parametrize("who", [SENDER, 3])
def test_nobody_is_named_however_the_workflow_found_them(office, who):  # noqa: F811
    """Only some emptied would say who is the sender, and a name that stays
    that a delegation wasn't followed, as the delegate sent it (E4.2)."""
    [chosen] = start(office, errand(someone(who)))
    make_anonymous(office)
    assert names_in(views(office, chosen)) == set() and all(v["assignee_hidden"] for v in views(office, chosen))
    own = call(office, who, "GET", f"/{chosen.id}").json()
    assert own["assignee"]["id"] == who and not own["assignee_hidden"]


def test_others_read_only_the_day_it_was_decided(office):  # noqa: F811
    """The time could be matched with what somebody did then, as in the log."""
    [task] = start(office, errand(someone(3)))
    office.later(minutes=5)
    decide(office, 3, task.id, "done")
    make_anonymous(office)
    assert {v["decided_at"][11:19] for v in views(office, task)} == {"00:00:00"}
    assert call(office, 3, "GET", f"/{task.id}").json()["decided_at"][11:19] != "00:00:00"


def test_one_that_was_always_anonymous_keeps_its_names(office):  # noqa: F811
    """Its workflow never knew who sent it, so no name can tell."""
    office.submission.user_id = office.submission.employee = None
    office.submission.respondent_key = "k"
    make_anonymous(office)
    [task] = start(office, errand(someone(3)))
    assert office.instance.requester_id is None and names_in(views(office, task)) == {3}
    assert not any(v["assignee_hidden"] for v in views(office, task))


@pytest.mark.parametrize("rule", [THEIRS, someone(3)])
def test_giving_a_task_to_a_suspect_tells_nothing(office, rule):  # noqa: F811
    """The answer is the same whether or not they are the sender."""
    def try_out(suspect):
        answer = reassign(office, task.id, suspect)
        body = answer.json()
        one, listed, entry = views(office, task)
        seen = [answer.status_code, body["can_reassign"], *(
            [v["assignee"] for v in (body, one, listed, entry)]
        ), one["why"]["reassigned"]]
        return seen

    [task] = start(office, errand(rule))
    make_anonymous(office)
    with office.engine.begin() as connection:
        before = connection.exec_driver_sql("SELECT assignee_id, trace FROM workflow_tasks").one()
    answers = []
    for suspect in (SENDER, 4):
        with office.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE workflow_tasks SET assignee_id = ?, trace = ?", tuple(before))
        answers.append(try_out(suspect))
    assert answers[0] == answers[1] == [200, True, None, None, None, None, []]


def test_already_asked_doesn_t_tell_whose_the_other_task_is(office):  # noqa: F811
    office.publish(errand(THEIRS, someone(3)))
    office.event()
    office.run()
    theirs, other = sorted(tasks(office), key=lambda t: t.position) if len(tasks(office)) == 2 else (None, None)
    assert (theirs.assignee_id, other.assignee_id) == (SENDER, 3)
    refused(reassign(office, other.id, SENDER), 422, "already_asked")
    make_anonymous(office)
    assert reassign(office, other.id, SENDER).status_code == 200
    # nor does it once an admin has chosen them: they have both now
    assert reassign(office, theirs.id, SENDER).status_code == 200


# --- the audit log ------------------------------------------------------------------

AUDITOR = ("audit:read", "workflows:read")


@pytest.fixture
def desk(office, monkeypatch):  # noqa: F811
    """The office with what the audit log reads of a response and its form."""
    for table, columns in (("submissions", ("customer_id INTEGER", "contact TEXT", "respondent_key TEXT")),):
        for column in columns:
            sql(office, f"ALTER TABLE {table} ADD COLUMN {column}")
    sql(office, "UPDATE forms SET organisation_id = 10")
    office.asked = []  # whose names a page looks up
    monkeypatch.setattr(audit_repo, "names", lambda db, *, organisation_id, wanted: (
        office.asked.append(wanted["employee"]) or {"employee": {i: f"P{i}" for i in wanted["employee"]}}
    ))
    # the responses the reader may review (audit.access.unreviewed_rows)
    office.readable = set()
    monkeypatch.setattr(audit_repo, "readable_responses", lambda db, ids, **who: office.readable & set(ids))
    return office


def events(world, query="", who=8, permissions=AUDITOR):  # noqa: F811
    answer = world.client.get(f"/audit/events{query}", headers=signed(world, who, *permissions))
    assert answer.status_code == 200, answer.text
    return answer.json()["items"]


def history(world, permissions=AUDITOR):  # noqa: F811
    answer = world.client.get("/audit/records/workflow_instance/1?limit=100", headers=signed(world, 8, *permissions))
    assert answer.status_code == 200, answer.text
    return answer.json()["items"]


OWN = {"submission.edited", "workflow.task_resubmitted"}


def request_id(world, action):  # noqa: F811
    """Of the request that wrote this entry. Only admins are shown it (E4.4)."""
    with world.engine.connect() as connection:
        return connection.exec_driver_sql(
            f"SELECT correlation_id FROM audit_events WHERE action = '{action}'"
        ).scalars().first()


def sent_again(world):  # noqa: F811
    """The sender resubmits by name, in one request that writes both entries."""
    task = returned(world)
    answer = call(world, SENDER, "POST", f"/{task.id}/resubmit", {"answers": {"1": "2"}, "decision_key": KEY})
    assert answer.status_code == 200, answer.text


def test_the_log_stops_naming_the_sender_once_the_form_is_anonymous(desk):
    sent_again(desk)
    named = {e["action"]: e for e in events(desk) if e["action"] in OWN}
    assert set(named) == OWN and {e["actor_id"] for e in named.values()} == {SENDER}
    assert {e["correlation_id"] for e in named.values()} == {None}
    request = request_id(desk, "workflow.task_resubmitted")
    assert request and {e["action"] for e in events(desk, f"?actor_id={SENDER}")} == OWN

    make_anonymous(desk)
    desk.asked.clear()
    shown = events(desk)
    assert [(e["actor_id"], e["ip"], e["correlation_id"]) for e in shown if e["action"] in OWN] == [(None, None, None)] * 2
    assert SENDER not in desk.asked[0] and SENDER not in {e["actor_id"] for e in shown}
    # what the entries no longer say can't be asked either
    for query in (f"?actor_id={SENDER}", f"?correlation_id={request}", f"?actor_id={SENDER}&action_prefix=submission.",
                  f"?actor_id={SENDER}&entity_type=workflow_instance&entity_id=1"):
        assert [e for e in events(desk, query) if e["action"] in OWN] == [], query
    # nor who decided: the workflow found them as the sender's manager
    assert events(desk, "?actor_id=3") == []
    assert {e["actor_id"] for e in shown if e["action"] == "workflow.task_decided"} == {None}
    # the record's own history says the same
    assert {e["actor_id"] for e in history(desk) if e["action"] in OWN} == {None}


def test_what_the_sender_did_in_their_own_task_is_not_theirs_in_the_log(desk):
    [task] = start(desk, errand(THEIRS))
    assert decide(desk, SENDER, task.id, "done").status_code == 200

    def decided(items):
        [found] = [e for e in items if e["action"] == "workflow.task_decided"]
        return found["actor_id"], found["ip"], found["correlation_id"]

    actor = decided(events(desk))[0]
    request = request_id(desk, "workflow.task_decided")
    assert actor == SENDER and decided(events(desk, f"?actor_id={SENDER}"))[0] == SENDER
    assert decided(events(desk, f"?correlation_id={request}"))[0] == SENDER
    make_anonymous(desk)
    desk.asked.clear()
    assert decided(events(desk)) == decided(history(desk)) == (None, None, None)
    assert all(SENDER not in asked for asked in desk.asked)
    assert events(desk, f"?actor_id={SENDER}") == events(desk, f"?correlation_id={request}") == []


@pytest.mark.parametrize("rule", [THEIRS, someone(3)])
def test_what_others_did_loses_its_actor_too(desk, rule):
    """As their name on the task: test_nobody_is_named_however_the_workflow_found_them."""
    [task] = start(desk, errand(rule))
    make_anonymous(desk)
    assert reassign(desk, task.id, 3).status_code == 200 and decide(desk, 3, task.id, "done").status_code == 200
    assert events(desk, "?actor_id=3") == []
    for items in (events(desk), history(desk)):
        [done] = [e for e in items if e["action"] == "workflow.task_decided"]
        assert (done["actor_id"], done["ip"], done["correlation_id"]) == (None, None, None)


def test_on_one_that_was_always_anonymous_others_keep_their_actor(desk):
    desk.submission.user_id = desk.submission.employee = None
    desk.submission.respondent_key = "k"
    make_anonymous(desk)
    sql(desk, "UPDATE submissions SET user_id = NULL, respondent_key = 'k' WHERE id = 500")
    [task] = start(desk, errand(someone(3)))
    assert decide(desk, 3, task.id, "done").status_code == 200
    [found] = [e for e in events(desk, "?actor_id=3")]
    assert (found["action"], found["actor_id"]) == ("workflow.task_decided", 3)
    # after retention nobody can tell whose it was
    sql(desk, "UPDATE workflow_tasks SET trace = '{}'")
    assert events(desk, "?actor_id=3") == []
    assert {e["actor_id"] for e in events(desk) if e["action"] == "workflow.task_decided"} == {None}


def test_a_page_asks_once_about_its_tasks(desk, monkeypatch):
    first, second = start(desk, asks(approval(someone(3), someone(4), mode="all")))
    for who, task in ((3, first), (4, second)):
        assert decide(desk, who, task.id).status_code == 200
    make_anonymous(desk)
    real, asked = audit_repo.tasks_of_others, []
    monkeypatch.setattr(audit_repo, "tasks_of_others",
                        lambda db, ids, **kw: asked.append((set(ids), kw)) or real(db, ids, **kw))
    actors = {e["actor_id"] for e in events(desk) if e["action"] == "workflow.task_decided"}
    assert actors == {None} and asked == [({first.id, second.id}, {"organisation_id": ORG})]


def test_a_page_asks_once_about_its_responses(desk, monkeypatch):
    sent_again(desk)
    real, asked = audit_repo.responses, []
    monkeypatch.setattr(audit_repo, "responses", lambda db, ids, **kw: asked.append((set(ids), kw)) or real(db, ids, **kw))
    assert len(events(desk)) > 5
    assert asked == [({500}, {"organisation_id": ORG})]


def test_the_runs_entries_keep_only_what_can_t_narrow_it_down(desk):
    start(desk, by_unit(HOLDS_HR))
    desk.publish(document(
        node("c", "condition", branches=[{"id": "eng", "when": {"==": [{"var": "requester.unit"}, 40]}}]),
        approval(HOLDS_HR, someone(5), mode="any"), node("ok", "end"), node("no", "end"),
        links=[("t", "next", "c"), ("c", "eng", "ask"), ("c", "default", "ok"), ("ask", "approved", "ok"),
               ("ask", "rejected", "no")],
    ), id=2)
    desk.event(id=99)
    desk.run()
    [task] = [t for t in tasks(desk) if t.instance_id == 2]
    reassign(desk, task.id, 3)
    desk.readable = {500}
    entries = [e for e in events(desk) if e["entity_type"] == "workflow_instance"]
    keys = {k for e in entries for k in e["data"]}
    assert {"port", "branch_index", "missing", "tasks", "node", "to_employee"} <= keys

    make_anonymous(desk)
    hidden = [e for e in events(desk) if e["entity_type"] == "workflow_instance"]
    assert len(hidden) == len(entries) and history(desk)
    for entry in [*hidden, *history(desk)]:
        assert set(entry["data"]) <= access.ANONYMOUS_RUN_DATA
    assert {"source", "submission_id", "step"} <= {k for e in hidden for k in e["data"]}
    for word in ("port", "branch", "missing", "node", "employee", "tasks", "error", "reason", "recipients"):
        assert not [k for k in access.ANONYMOUS_RUN_DATA if word in k]


def entry(id, action="submission.edited", *, of=500, organisation_id=ORG, **more):
    about = {"entity_type": "submission", "entity_id": of} if action.startswith("submission.") else {
        "entity_type": "workflow_instance", "entity_id": 1, "data": {"submission_id": of}}
    return AuditEvent(**{"id": id, "organisation_id": organisation_id, "severity": 1, "action": action, "actor_id": SENDER,
                         "ip": "10.0.0.2", **about, **more})


@pytest.mark.parametrize("action", sorted(OWN))
@pytest.mark.parametrize("row, form, hidden", [
    ({"user_id": 2}, ("questionnaire", "{}"), False),
    ({"user_id": 2}, ("questionnaire", '{"anonymous": false}'), False),
    ({"user_id": 2}, ("questionnaire", '{"anonymous": true}'), True),
    ({"user_id": 2}, ("exam", '{"anonymous": true}'), False),  # only questionnaires can be
    ({"respondent_key": "'k'"}, ("questionnaire", "{}"), True),  # answered anonymously
    ({"customer_id": 9, "respondent_key": "'k'"}, ("questionnaire", "{}"), False),
    ({}, ("questionnaire", "{}"), False),
    (None, ("questionnaire", "{}"), True),  # deleted: nobody can tell any more
    ({"user_id": 2, "organisation_id": OTHER}, ("questionnaire", "{}"), None),  # never told as theirs
])
def test_the_page_and_the_filter_go_by_the_same_rule(desk, action, row, form, hidden):
    sql(desk, "DELETE FROM submissions")
    sql(desk, f"UPDATE forms SET type = '{form[0]}', settings = '{form[1]}'")
    if row is not None:
        values = {"id": 500, "form_id": 7, "organisation_id": ORG, "user_id": "NULL", **row}
        sql(desk, f"INSERT INTO submissions ({', '.join(values)}) VALUES ({', '.join(map(str, values.values()))})")
    desk.add([entry(1, action, occurred_at=desk.now)])
    [shown] = events(desk)
    if hidden is None:
        assert shown["actor_id"] is None
        return
    assert (shown["actor_id"] is None) == hidden
    assert (events(desk, f"?actor_id={SENDER}") == []) == hidden


def test_an_entry_that_lost_its_response_s_id_is_hidden(desk):
    desk.add([entry(1, "workflow.task_resubmitted", occurred_at=desk.now, data={"too_large": 9000})])
    assert events(desk)[0]["actor_id"] is None and events(desk, f"?actor_id={SENDER}") == []


def test_the_filter_on_postgres_and_only_with_a_filter():
    sent = []

    class Asked:
        def execute(self, stmt):
            sent.append(str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})))
            return self

        def scalars(self):
            return self

        def all(self):
            return []

    audit_repo.list_events(Asked(), organisation_id=ORG)
    audit_repo.list_events(Asked(), organisation_id=ORG, actor_id=SENDER)
    # those with their time, then those that say only the day
    plain, _, filtered, _ = (" ".join(s.split()) for s in sent)
    # without a filter only who answered a form step is left out (E4.1), and what says only its day
    assert plain.count("EXISTS") == 3 and "submission.edited" not in plain
    assert "(audit_events.action NOT IN ('workflow.task_answered', 'workflow.task_delegated', " \
           "'workflow.task_undelegated')) OR CASE" in plain
    assert "NOT IN ('submission.edited', 'workflow.task_resubmitted', 'workflow.task_claimed', " \
           "'workflow.task_decided', 'workflow.deadline_paused', 'workflow.deadline_resumed')) OR (EXISTS" in filtered
    assert "workflow_tasks.organisation_id = audit_events.organisation_id" in filtered
    audit_repo.tasks_of_others(Asked(), {5}, organisation_id=ORG)
    assert "workflow_tasks.organisation_id = 10" in sent[-1]
    assert "audit_events.data ->> 'submission_id'" in filtered and "forms.settings ->> 'anonymous'" in filtered
    audit_repo.responses(Asked(), {500}, organisation_id=ORG)
    assert "submissions.organisation_id = 10 AND forms.organisation_id = 10" in " ".join(sent[-1].split())


# --- what a picker's answer stands for ------------------------------------------------


@pytest.fixture
def pickers(office, monkeypatch):  # noqa: F811
    """The form also asks for a branch, one of a list, a country, and a
    branch that nobody is shown."""
    lists = {30: LookupList(id=30, organisation_id=ORG, items=[
        {"code": "sick", "en": "Sick leave", "ar": "إجازة مرضية"}, {"code": "paid", "en": "Paid leave"},
    ]), 31: LookupList(id=31, organisation_id=OTHER, items=[{"code": "x", "en": "Their secret"}])}
    monkeypatch.setattr(lists_repo, "get_list", lambda db, id: lists.get(id))
    for id, config, rule in (
        (11, {"source": "branch"}, None), (12, {"source": "list", "list_id": 30}, None), (13, {"source": "country"}, None),
        (14, {"source": "branch"}, {"==": [{"var": "q.days"}, 99]}), (15, {"source": "branch"}, None),
        (16, {"source": "list", "list_id": 31}, None), (17, {"source": "list", "list_id": 30}, None),
    ):
        office.form.fields.append(FormField(
            id=id, key=f"p{id}", question="Pick", type="lookup", order=id, is_required=False, score_weight=0.0,
            config=config, visible_if=rule,
        ))
    office.submission.form_version = republish(office.form)
    office.submission.answers = {
        **office.submission.answers, "11": "50", "12": "sick", "13": "EG", "14": "50", "15": "60", "16": "x", "17": "gone",
    }
    return office


def labels(world, who, task, locale="en", *permissions):  # noqa: F811
    answer = world.client.get(
        f"/workflow-tasks/{task.id}", headers={**signed(world, who, *permissions), "Accept-Language": locale})
    assert answer.status_code == 200, answer.text
    return answer


def test_a_picker_s_answer_comes_with_its_name(pickers):
    [task] = start(pickers, asks(approval()))
    answer = labels(pickers, 3, task)
    shown = {a["key"]: a["label"] for a in answer.json()["request"]["answers"]}
    assert shown == {
        "days": None, "why": None, "p11": "Mall", "p12": "Sick leave", "p13": None,
        # another organisation's branch and list, and an item that is gone
        "p15": None, "p16": None, "p17": None,
    }
    assert "Theirs" not in answer.text and "Their secret" not in answer.text
    arabic = {a["key"]: a["label"] for a in labels(pickers, 3, task, "ar").json()["request"]["answers"]}
    assert (arabic["p12"], arabic["p11"]) == ("إجازة مرضية", "Mall")
    # the answer to a decision reads the same
    decided = decide(pickers, 3, task.id).json()["request"]["answers"]
    assert {a["key"]: a["label"] for a in decided} == shown


def test_the_names_are_only_for_who_reads_the_answers(pickers):
    [task] = start(pickers, asks(approval()))
    answer = labels(pickers, 8, task, "en", "workflows:read")
    assert answer.json()["request"] is None and "Sick leave" not in answer.text


def test_no_picker_names_a_person():
    """A source that did would need a rule for anonymous responses first."""
    from typing import get_args

    from modules.forms.dto import LookupSource
    assert set(get_args(LookupSource)) == {"country", "city", "branch", "list"}
