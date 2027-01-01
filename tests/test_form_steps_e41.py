"""E4.1: a form as a step (approvals.form, workflow_tasks.service.answer and
finish_form): who fills it in, what later rules read of it, and what never
gets out. The engine and the requests run for real, on workflow_world.py; the
forms and responses are the world's."""

from types import SimpleNamespace

import pytest

import db as database
from common.errors import AppError
from common.events.registry import handlers_for
from modules.audit import access as audit_access
from modules.events.model import OutboxEvent
from modules.forms import repository as forms_repo
from modules.forms.model import FormField
from modules.retention import repository as retention_repo
from modules.submissions import repository as subs_repo
from modules.submissions import service as submissions_service
from modules.workflow_tasks import repository, service
from modules.workflows import deadlines
from tests.conftest import make_form, make_submission, republish
from tests.test_workflow_tasks_e35 import (
    A, HOLDS_HR, KEY, approval, call, inbox, make_anonymous, office, person, reassign, refused, signed,  # noqa: F401
    someone, tasks,
)
from tests.workflow_world import ORG, OTHER, SECRET, document, node, tell, world  # noqa: F401  (a fixture)

COVER = "Marrakesh"  # the answer to the step's form


@pytest.fixture
def desk(office, monkeypatch):  # noqa: F811
    """Form 8, only for unit 50, asks who covers."""
    form = make_form(published=False, id=8, name="Handover", type="questionnaire", sections=None, settings={},
                     created_by=9, assigned_to_units=[50])
    form.fields = [
        FormField(id=11, key="cover", question="Who covers?", type="text", order=1, is_required=True,
                  score_weight=0.0),
        FormField(id=12, key="how", question="How?", type="single_choice", order=2, is_required=False,
                  score_weight=0.0, options=["Phone", "Mail"], config={"allow_other": True}),
    ]
    office.other, office.form_gone = form, False
    republish(form)

    def snapshots(db, ids, organisation_id):
        assert organisation_id == ORG
        return {8: SimpleNamespace(
            id=8, name=form.name, type=form.type, is_active=form.is_active, submitter_type=form.submitter_type,
            settings=form.settings, snapshot={},
        )} if 8 in ids and not form.is_archived else {}

    def create(db, *, commit, **values):
        assert commit is False  # the task and its response are saved together
        id = 800 + len([i for i in office.submissions if i >= 800])
        office.submissions[id] = made = make_submission(form, id=id, status="in_progress", **{
            k: v for k, v in values.items() if k not in ("form_id", "form_version_id")
        })
        made.employee = office.people.get(made.user_id)
        with office.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO submissions (id, form_id, organisation_id, user_id, status) "
                                       "VALUES (?, 8, 10, ?, 'in_progress')", (id, made.user_id))
        return made

    def find_open(db, *, form_id, user_id, **_):
        return next((s for s in office.submissions.values()
                     if (s.form_id, s.user_id, s.status) == (form_id, user_id, "in_progress")), None)

    with office.engine.begin() as connection:
        connection.exec_driver_sql("ALTER TABLE submissions ADD COLUMN status TEXT DEFAULT 'submitted'")
    monkeypatch.setattr(forms_repo, "published_snapshots", snapshots)
    monkeypatch.setattr(forms_repo, "get_form", lambda db, id: {7: office.form, 8: form}.get(id))
    monkeypatch.setattr(forms_repo, "described", lambda db, ids, organisation_id: {
        i: form for i in ids if (i, organisation_id) == (8, ORG) and not office.form_gone
    })
    monkeypatch.setattr(forms_repo, "hold_forms", lambda db, ids, organisation_id: {
        i: f for i, f in ((7, office.form), (8, form)) if i in ids and f.organisation_id == organisation_id
    })
    monkeypatch.setattr(subs_repo, "lock_respondent", lambda *a: None)
    monkeypatch.setattr(subs_repo, "find_open_submission", find_open)
    monkeypatch.setattr(subs_repo, "count_finalized_attempts", lambda db, **kw: 3)
    monkeypatch.setattr(subs_repo, "create_submission", create)
    monkeypatch.setattr(subs_repo, "lock_status", lambda db, id: office.submissions[id].status)
    return office


def steps(*assignee, then=(), **config):
    """trigger -> the form -> a condition on its answer -> found / missing."""
    form = node("fill", "form", form_id=8, assignee=(assignee or [someone(3)])[0], **config)
    return document(
        form, *then, node("c", "condition", branches=[{"id": "b", "when": {"==": [{"var": "forms.fill.cover"}, COVER]}}]),
        node("found", "end"), node("missing", "end", outcome="rejected"),
        links=[("t", "next", "fill"), *([("fill", "next", then[0]["id"]), (then[0]["id"], "next", "c")] if then else
                                       [("fill", "next", "c")]),
               ("c", "b", "found"), ("c", "default", "missing")],
    )


def begin(world, *args, **config):  # noqa: F811
    world.publish(steps(*args, **config))
    world.event()
    world.run()
    return tasks(world)[0]


def answer(world, who, task):  # noqa: F811
    return call(world, who, "POST", f"/{task.id}/answer")


def begun(world, who, task):  # noqa: F811
    done = answer(world, who, task)
    assert done.status_code == 200, done.text
    return done.json()["submission_id"]


def send(world, id, cover=COVER, **more):  # noqa: F811
    """The respondent sends it, and the relay hands its event on."""
    sent = world.submissions[id]
    sent.status, sent.answers = "submitted", {"11": cover, **more}
    with world.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE submissions SET status = 'submitted' WHERE id = ?", (id,))
    relay(world, id)


def relay(world, id, event_type="submission.submitted", organisation_id=ORG):  # noqa: F811
    handlers_for(event_type)["workflows.answered"](None, OutboxEvent(
        id=5, event_type=event_type, aggregate_type="submission", aggregate_id=id, organisation_id=organisation_id,
        payload={},
    ))


def read(world, who, task, *permissions):  # noqa: F811
    done = call(world, who, "GET", f"/{task.id}", None, *permissions)
    assert done.status_code == 200, done.text
    return done.json()


# --- asking and answering ---


def test_the_answer_decides_which_way_it_goes(desk):
    task = begin(desk, instructions="Say who.")
    assert (task.kind, task.status, task.assignee_id, desk.instance.status) == ("form", "open", 3, "waiting")
    assert [(n.recipient_id, n.template) for n in desk.told] == [(3, "workflow.form")]
    shown = read(desk, 3, task)
    assert (shown["can_answer"], shown["can_decide"], shown["can_resubmit"]) == (True, False, False)
    assert shown["form_step"] == {"form_id": 8, "form_name": "Handover"} and shown["instructions"] == "Say who."
    assert shown["answer_submission_id"] is None
    # 3 is in unit 40, and has answered it more often than it allows
    desk.other.settings = {"one_response_per_person": True}
    first = answer(desk, 3, task).json()
    assert first == {"submission_id": 800, "form_id": 8} == answer(desk, 3, task).json()
    assert desk.submissions[800].user_id == 3 and read(desk, 3, task)["answer_submission_id"] == 800
    send(desk, 800)
    done = tasks(desk)[0]
    assert (done.status, done.outcome, done.decided_by) == ("done", "done", 3)
    desk.run()
    assert (desk.instance.status, desk.instance.current_node_id) == ("completed", "found")
    decision = desk.instance.decisions["fill"]
    assert (decision["outcome"], decision["by"], decision["submission_id"]) == ("done", 3, 800)


def test_the_answers_are_never_copied_or_logged(desk):
    send(desk, begun(desk, 3, begin(desk)))
    desk.run()
    for table in ("workflow_instances", "workflow_tasks", "audit_events"):
        assert COVER not in str(desk.rows_of(table))
    [entry] = desk.log("workflow.task_answered")
    assert entry.actor_id is None and entry.data["source"] == "submission.submitted" and "800" not in str(entry.data)


def test_a_message_quotes_it_as_it_was_written(desk):
    quoting = tell(someone(4), params={"title": {"var": "forms.fill.cover"}, "body": {"var": "forms.fill.how"}})
    send(desk, begun(desk, 3, begin(desk, then=(quoting,))), **{"12": "By pigeon"})
    desk.run()
    assert {k: desk.told[-1].params[k] for k in ("title", "body")} == {"title": COVER, "body": "By pigeon"}


@pytest.mark.parametrize("recipient, told", [
    ({"kind": "role", "role_id": 8, "unit_id": 40}, [7]), (someone(6), [6]),
])
def test_a_message_that_quotes_it_misses_who_it_is_about(desk, recipient, told):
    """Unless the rule names them on purpose, as for the first response."""
    quoting = tell(recipient, params={"title": {"var": "forms.fill.cover"}, "body": "x"})
    send(desk, begun(desk, 3, begin(desk, then=(quoting,))))
    desk.submissions[800].subject_employee_id = 6
    before = len(desk.told)
    desk.run()
    assert [n.recipient_id for n in desk.told[before:]] == told


def test_one_that_quotes_only_the_first_response_does_not(desk):
    plain = tell({"kind": "role", "role_id": 8, "unit_id": 40}, params={"title": "x", "body": {"var": "q.days"}})
    send(desk, begun(desk, 3, begin(desk, then=(plain,))))
    desk.submissions[800].subject_employee_id = 6
    before = len(desk.told)
    desk.run()
    assert [n.recipient_id for n in desk.told[before:]] == [6, 7]


def test_once_sent_there_is_nothing_more_to_do(desk):
    task = begin(desk)
    id = begun(desk, 3, task)
    desk.submissions[id].status = "submitted"  # the relay hasn't run yet
    shown = read(desk, 3, task)
    assert (shown["status"], shown["can_answer"], shown["answer_submission_id"]) == ("open", False, id)
    refused(answer(desk, 3, task), 409, "already_answered")
    send(desk, id)
    log = len(desk.log())
    relay(desk, id)  # again
    assert len(desk.log()) == log and tasks(desk)[0].status == "done"
    refused(answer(desk, 3, task), 409, "closed")


def test_it_cannot_be_decided_like_a_task(desk):
    task = begin(desk)
    refused(call(desk, 3, "POST", f"/{task.id}/decide", {"outcome": "done", "decision_key": KEY}), 422, "wrong_outcome")


def test_only_a_form_task_is_answered(desk):
    desk.publish(document(node("ask", "task", assignees=[someone(3)]), node("d", "end"),
                          links=[("t", "next", "ask"), ("ask", "next", "d")]))
    desk.event()
    desk.run()
    task = tasks(desk)[0]
    refused(answer(desk, 3, task), 409, "not_a_form")
    shown = read(desk, 3, task)
    assert (shown["can_answer"], shown["form_step"], shown["answer_submission_id"]) == (False, None, None)


@pytest.mark.parametrize("change, code", [
    ({"is_active": False}, "public_forms.closed"), ({"is_archived": True}, "submissions.form_archived"),
    ({"submitter_type": ["customer"]}, "submissions.submitter_not_allowed"),
])
def test_being_asked_does_not_open_a_closed_form(desk, change, code):
    task = begin(desk)
    for name, value in change.items():
        setattr(desk.other, name, value)
    assert answer(desk, 3, task).json()["error"] == code
    assert tasks(desk)[0].answer_submission_id is None


@pytest.mark.parametrize("change, error", [
    ({"settings": {"anonymous": True}}, "form_anonymous"), ({"is_active": False}, "form_unavailable"),
    ({"is_archived": True}, "form_unavailable"), ({"submitter_type": ["customer"]}, "form_unavailable"),
])
def test_a_form_nobody_could_answer_stops_it(desk, change, error):
    for name, value in change.items():
        setattr(desk.other, name, value)
    desk.publish(steps())
    desk.event()
    desk.run()
    assert (desk.instance.status, desk.instance.error) == ("failed", error) and tasks(desk) == []


def test_a_form_made_anonymous_since_is_not_answered_for_a_task(desk):
    task = begin(desk)
    desk.other.settings = {"anonymous": True}
    refused(answer(desk, 3, task), 409, "form_anonymous")
    assert tasks(desk)[0].answer_submission_id is None


def test_sent_from_another_tab_just_then(desk, monkeypatch):
    task = begin(desk)
    monkeypatch.setattr(subs_repo, "lock_status", lambda db, id: "submitted")
    assert answer(desk, 3, task).json()["error"] == "submissions.locked"
    assert tasks(desk)[0].answer_submission_id is None


def test_one_response_never_answers_two_tasks(desk):
    desk.respond(501)
    first = begin(desk)
    desk.event(submission=501, id=78)
    desk.run()
    second = tasks(desk)[1]
    begun(desk, 3, first)
    refused(answer(desk, 3, second), 409, "answer_other_first")
    send(desk, 800)
    assert [t.status for t in tasks(desk)] == ["done", "open"]
    assert begun(desk, 3, second) == 801


# --- whose it is ---


def test_a_role_s_form_is_taken_by_whoever_begins(desk):
    task = begin(desk, HOLDS_HR)
    shown = read(desk, 6, task)
    assert (shown["can_answer"], shown["can_claim"], shown["assignee"]) == (True, True, None)
    assert begun(desk, 6, task) == 800 and tasks(desk)[0].assignee_id == 6
    [entry] = desk.log("workflow.task_claimed")
    assert entry.actor_id == 6
    refused(answer(desk, 7, task), 409, "already_claimed")
    refused(answer(desk, 8, task), 404, "not_found")  # the same role in another unit
    begun(desk, 6, task)
    assert len(desk.log("workflow.task_claimed")) == 1


def test_not_whoever_the_response_is_about(desk):
    desk.submission.subject_employee_id = 6
    task = begin(desk, HOLDS_HR)
    refused(answer(desk, 6, task), 404, "not_found")
    assert begun(desk, 7, task) == 800


def test_who_only_looks_after_workflows_is_not_told_which_response_it_is(desk):
    task = begin(desk)
    begun(desk, 3, task)
    shown = read(desk, 4, task, "workflows:read")
    assert (shown["answer_submission_id"], shown["can_answer"]) == (None, False)
    refused(answer(desk, 4, task), 404, "not_found")


@pytest.mark.parametrize("to", ["reassign", "deadline"])
def test_given_to_another_it_starts_afresh(desk, to, monkeypatch):
    monkeypatch.setattr(deadlines, "_now", lambda: desk.now)
    late = {"amount": 1, "unit": "hours", "clock": "calendar", "escalation": {
        "kind": "reassign", "to": {"kind": "unit_head", "unit_id": 40},
    }}
    task = begin(desk, someone(4), deadline=late)
    begun(desk, 4, task)
    if to == "reassign":
        assert reassign(desk, task.id, 3).status_code == 200
    else:
        desk.later(hours=1)
        with database.system_session() as db:
            due = deadlines.due(db)
        assert deadlines.run(due)["overdue"] == 1
    assert (tasks(desk)[0].assignee_id, tasks(desk)[0].answer_submission_id) == (3, None)
    send(desk, 800)  # what 4 had begun answers nothing now
    assert tasks(desk)[0].status == "open" and desk.instance.status == "waiting"
    assert begun(desk, 3, task) == 801


@pytest.fixture
def due(desk, monkeypatch):
    """A form step for 4 with an hour to do it, a reminder at half of that,
    and then the head of unit 40."""
    monkeypatch.setattr(deadlines, "_now", lambda: desk.now)
    return begin(desk, someone(4), deadline={
        "amount": 1, "unit": "hours", "clock": "calendar", "remind_at_percent": 50,
        "escalation": {"kind": "reassign", "to": {"kind": "unit_head", "unit_id": 40}},
    })


def look(world):  # noqa: F811
    with database.system_session() as db:
        found = deadlines.due(db)
    return deadlines.run(found)


def test_what_was_sent_is_not_lost_when_the_task_is_given_on(desk, due):
    id = begun(desk, 4, due)
    asked = ("workflows:read", "workflows:publish")
    assert read(desk, 8, due, *asked)["can_reassign"] is True
    desk.submissions[id].status = "submitted"  # the relay hasn't run yet
    assert read(desk, 8, due, *asked)["can_reassign"] is False
    refused(reassign(desk, due.id, 3), 409, "not_reassignable")
    send(desk, id)
    assert (tasks(desk)[0].status, tasks(desk)[0].decided_by) == ("done", 4)


@pytest.mark.parametrize("minutes", [30, 60])
def test_nor_when_its_time_is_up(desk, due, minutes):
    id = begun(desk, 4, due)
    desk.submissions[id].status = "late"
    told, log = len(desk.told), len(desk.log())
    desk.later(minutes=minutes)
    assert look(desk)["skipped"] == 1
    assert (len(desk.told), len(desk.log())) == (told, log) and "sla.breached" not in desk.emitted
    assert (tasks(desk)[0].assignee_id, tasks(desk)[0].overdue_at) == (4, None)
    desk.submissions[id].status = "submitted"
    send(desk, id)
    assert tasks(desk)[0].status == "done"


def test_an_attempt_whose_time_ran_out_holds_nothing(desk, due):
    id = begun(desk, 4, due)
    assert read(desk, 4, due)["answer_submission_id"] == id
    desk.submissions[id].status = "expired"
    shown = read(desk, 4, due)
    assert (shown["answer_submission_id"], shown["can_answer"]) == (None, True)
    assert begun(desk, 4, due) == 801
    desk.submissions[801].status = "expired"
    assert reassign(desk, due.id, 3).status_code == 200


@pytest.mark.parametrize("values", [{"user_id": 4}, {"user_id": None}, {"status": "in_progress"}])
def test_only_its_own_person_s_sent_response_ends_it(desk, values):
    id = begun(desk, 3, begin(desk))
    desk.submissions[id].status = "submitted"
    for name, value in values.items():
        setattr(desk.submissions[id], name, value)
    relay(desk, id)
    assert tasks(desk)[0].status == "open"


def test_an_event_of_another_organisation_ends_nothing(desk):
    id = begun(desk, 3, begin(desk))
    desk.submissions[id].status = "submitted"
    relay(desk, id, organisation_id=OTHER)
    assert tasks(desk)[0].status == "open"


# --- being asked stands in for the unit, while they answer ---


def may_open(world, who):  # noqa: F811
    """As the picker options of form 8 ask (forms.controller.lookup_options)."""
    from modules.auth.dto import EmployeePrincipal

    p = world.people[who]
    employee = EmployeePrincipal(id=who, jti="j", organisation_id=p.organisation_id, unit_id=p.unit_id)
    with database.organisation_session(p.organisation_id) as db:
        try:
            submissions_service.ensure_can_answer(db, world.other, employee)
        except AppError as exc:
            assert exc.status_code in (403, 404)
            return False
        return True


def test_only_while_their_own_attempt_for_the_task_is_open(desk):
    task = begin(desk)
    assert may_open(desk, 4) and not may_open(desk, 3)  # 4 is in its unit; to be asked isn't enough
    id = begun(desk, 3, task)
    assert may_open(desk, 3) and not may_open(desk, 6) and not may_open(desk, 90)
    send(desk, id)
    assert not may_open(desk, 3)


def test_not_once_it_is_somebody_else_s_or_over(desk):
    task = begin(desk)
    begun(desk, 3, task)
    reassign(desk, task.id, 6)
    assert not may_open(desk, 3) and not may_open(desk, 6)
    begun(desk, 6, task)
    assert may_open(desk, 6)
    desk.change(status="failed")
    assert not may_open(desk, 6)


def test_a_closed_form_stays_closed(desk):
    begun(desk, 3, begin(desk))
    desk.other.is_active = False
    with pytest.raises(AppError):
        with database.organisation_session(ORG) as db:
            submissions_service.ensure_can_answer(db, desk.other, SimpleNamespace(id=3, organisation_id=ORG))


# --- what later rules read ---


@pytest.mark.parametrize("change", [
    lambda w: w.submissions.pop(800), lambda w: setattr(w.submissions[800], "anonymised_at", w.now),
    lambda w: setattr(w.other, "settings", {"anonymous": True}),
])
def test_an_answer_that_is_gone_or_nobody_s_reads_as_missing(desk, change):
    wait = node("w", "wait", duration={"amount": 1, "unit": "days"})
    send(desk, begun(desk, 3, begin(desk, then=(wait,))))
    desk.run()
    assert desk.instance.status == "waiting"
    change(desk)
    desk.later(days=1)
    desk.run()
    assert desk.instance.current_node_id == "missing"


# --- retention ---


def retain(world, id):  # noqa: F811
    with database.SystemSession() as db:
        retention_repo.clear_workflow_data(db, organisation_id=ORG, submission_ids=[id])
        db.commit()
    world.submissions[id].anonymised_at = world.now


@pytest.mark.parametrize("which", [500, 800])
def test_retention_of_either_response_parts_the_two(desk, which):
    """The one it started with, or the one sent in the step."""
    wait = node("w", "wait", duration={"amount": 1, "unit": "days"})
    send(desk, begun(desk, 3, begin(desk, then=(wait,))))
    desk.run()
    assert desk.instance.decisions["fill"]["submission_id"] == 800 and desk.instance.decisions["fill"]["by"] == 3
    retain(desk, which)
    assert not {"submission_id", "by"} & set(desk.instance.decisions["fill"])
    assert "submission_id" not in desk.instance.decisions["fill"]
    assert tasks(desk)[0].answer_submission_id is None


def test_nor_are_they_joined_after_it(desk):
    task = begin(desk)
    retain(desk, 500)
    send(desk, begun(desk, 3, task))
    desk.run()
    assert tasks(desk)[0].answer_submission_id is None and "submission_id" not in desk.instance.decisions["fill"]
    assert desk.instance.status == "completed"


def test_an_anonymous_response_s_log_hides_which_task_it_was():
    assert "task_id" not in audit_access.ANONYMOUS_RUN_DATA


# --- starting the attempt itself ---


def test_asked_stands_in_for_the_unit_and_the_limit_only(desk):
    from modules.auth.dto import EmployeePrincipal

    desk.other.settings = {"one_response_per_person": True}
    employee = EmployeePrincipal(id=3, jti="j", organisation_id=ORG, unit_id=40)
    with pytest.raises(AppError) as unit:
        submissions_service.start_submission(None, form_id=8, principal=employee)
    assert unit.value.code == "submissions.not_your_unit"
    made = submissions_service.start_submission(None, form_id=8, principal=employee, asked=True)
    assert made.attempt_number == 4
    theirs = EmployeePrincipal(id=90, jti="j", organisation_id=OTHER, unit_id=60)
    with pytest.raises(AppError) as other:
        submissions_service.start_submission(None, form_id=8, principal=theirs, asked=True)
    assert (other.value.status_code, other.value.code) == (404, "forms.not_found")
