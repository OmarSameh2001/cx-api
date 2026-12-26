"""E3.7: whoever a workflow asks to decide on a response may open the files in
the answers they are shown, and nothing more. The rule is the inbox's own
(workflow_tasks.service._is_theirs). The engine, the queries and the requests
run for real, on the SQLite of workflow_world.py."""

import pathlib
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

import db as database
from common.services import storage as storage_mod
from common.services.images import ImagePolicy
from common.services.storage.base import UploadTarget
from config import FilesEnv
from modules.auth.dto import EmployeePrincipal
from modules.files import controller, service
from modules.files.model import StoredFile
from modules.forms import behaviour
from modules.forms.model import FormField
from modules.workflow_tasks import repository as tasks_repo
from tests.conftest import employee_token, republish
from tests.test_files import FakeStorage
from tests.test_workflow_tasks_e35 import (  # noqa: F401  (office is a fixture)
    A, HOLDS_HR, HR, KEY, R, approval, asks, call, decide, office, reassign, returned, signed, someone, start, tasks,
    world,
)
from tests.workflow_world import ORG, OTHER

PROOF, UNSEEN, LOOSE, ELSEWHERE = 1, 2, 3, 4  # file ids
SENDER = 2

_FILES = """
CREATE TABLE files (
    id INTEGER PRIMARY KEY, organisation_id INTEGER, purpose TEXT, provider TEXT, key TEXT, name TEXT,
    content_type TEXT, size INTEGER, checksum TEXT, status TEXT, width INTEGER, height INTEGER, variants TEXT,
    processing TEXT, replacement TEXT, owner_employee_id INTEGER, owner_token_hash TEXT, form_id INTEGER,
    field_id INTEGER, attached_type TEXT, attached_id INTEGER, created_at DATETIME, completed_at DATETIME,
    deleted_at DATETIME
)
"""


def a_file(id, field_id, submission_id=500, name="proof.pdf"):
    return StoredFile(
        id=id, organisation_id=ORG, purpose="form_answer", provider="s3", key=f"org/10/form_answer/{id:032x}.pdf",
        name=name, content_type="application/pdf", size=10, status="ready", processing="none",
        owner_employee_id=SENDER, owner_token_hash="f00d" * 16, form_id=7, field_id=field_id,
        attached_type="submission", attached_id=submission_id,
    )


@pytest.fixture
def desk(office, monkeypatch):  # noqa: F811
    """The office, where the form also asks for files: 3 is always asked, and
    4 only after 99 days, which nobody took."""
    storage = FakeStorage()
    monkeypatch.setattr(FilesEnv, "STORAGE_PROVIDER", "s3")
    storage_mod.set_storage_for_tests("s3", storage)
    for id, key, rule in ((3, "proof", None), (4, "unseen", {"==": [{"var": "q.days"}, 99]})):
        office.form.fields.append(FormField(
            id=id, key=key, question=key, type="file", order=id, is_required=False, score_weight=0.0, visible_if=rule,
        ))
    office.submission.form_version = republish(office.form)
    office.submission.answers = {
        **office.submission.answers, "3": {"file_id": PROOF, "name": "proof.pdf"}, "4": [{"file_id": UNSEEN}],
    }
    with office.engine.begin() as connection:
        connection.exec_driver_sql(_FILES)
    # LOOSE is attached to the response, and in none of its answers
    office.add([a_file(PROOF, 3), a_file(UNSEEN, 4), a_file(LOOSE, 3), a_file(ELSEWHERE, 3, submission_id=501)])
    yield office
    storage_mod.reset_storage_for_tests()


def ask(world, who, path, *permissions):  # noqa: F811
    return world.client.get(f"/files{path}", headers=signed(world, who, *permissions))


def listing(world, who, *permissions, submission=500):  # noqa: F811
    return ask(world, who, f"?attached_type=submission&attached_id={submission}", *permissions)


def opens(world, who, *permissions, file=PROOF) -> bool:  # noqa: F811
    """Whether they can: the file, its link and the response's list must agree."""
    one, link, all_ = ask(world, who, f"/{file}", *permissions), ask(world, who, f"/{file}/link", *permissions), listing(
        world, who, *permissions)
    if one.status_code == 200:
        assert link.status_code == 200 and link.json()["url"].startswith("https://storage.test/")
        assert file in [f["id"] for f in all_.json()["items"]]
        return True
    for answer in (one, link):
        assert (answer.status_code, answer.json()["error"]) == (404, "files.not_found")
    assert all_.status_code in (403, 404) or file not in [f["id"] for f in all_.json()["items"]]
    return False


def sql(world, statement):  # noqa: F811
    with world.engine.begin() as connection:
        connection.exec_driver_sql(statement)


# --- whose task it is ----------------------------------------------------------------


def test_who_is_asked_opens_the_files_and_nobody_else_does(desk):
    assert not opens(desk, 3)
    start(desk, asks(approval()))
    assert opens(desk, 3)
    # same unit and role, and whoever only looks after workflows
    for who, permissions in ((4, ()), (6, ()), (8, ("workflows:read", "workflows:update", "workflows:publish"))):
        assert not opens(desk, who, *permissions)
    assert desk.client.get(f"/files/{PROOF}").status_code == 401


def test_a_role_s_holders_in_the_unit_until_one_of_them_takes_it(desk):
    [task] = start(desk, asks(approval(HOLDS_HR)))
    assert opens(desk, 6) and opens(desk, 7)
    assert not opens(desk, 8)  # the same role in another unit
    assert call(desk, 6, "POST", f"/{task.id}/claim").status_code == 200
    assert opens(desk, 6) and not opens(desk, 7)


def test_who_decided_still_can_and_who_was_no_longer_asked_as_for_the_answers(desk):
    first, second = start(desk, asks(approval(someone(3), someone(4), mode="any")))
    assert decide(desk, 3, first.id).status_code == 200
    assert tasks(desk)[1].status == "cancelled"
    for who, task in ((3, first), (4, second)):
        read = call(desk, who, "GET", f"/{task.id}")
        assert opens(desk, who) == (read.status_code == 200 and read.json()["request"] is not None)
    assert opens(desk, 3)


def test_a_role_s_task_that_is_cancelled_is_nobody_s(desk):
    start(desk, asks(approval(HOLDS_HR)))
    assert opens(desk, 6)
    sql(desk, "UPDATE workflow_tasks SET status = 'cancelled'")
    assert not opens(desk, 6)


def test_not_before_their_turn_nor_when_it_never_comes(desk):
    first, second = start(desk, asks(approval(someone(3), someone(4), mode="sequential")))
    assert (second.status, opens(desk, 3), opens(desk, 4)) == ("pending", True, False)
    decide(desk, 3, first.id, R)
    assert tasks(desk)[1].status == "cancelled" and not opens(desk, 4)


def test_it_ends_when_the_task_goes_to_somebody_else(desk):
    [task] = start(desk, asks(approval()))
    assert opens(desk, 3) and not opens(desk, 4)
    assert reassign(desk, task.id, 4).status_code == 200
    assert not opens(desk, 3) and opens(desk, 4)


def test_the_sender_and_reviewers_open_them_as_before(desk):
    assert opens(desk, SENDER) and opens(desk, SENDER, file=UNSEEN)
    assert not opens(desk, 8, "submissions:read")  # a reviewer of another unit
    desk.people[8].unit_id = 40
    assert opens(desk, 8, "submissions:read")
    desk.form.created_by = 4
    assert opens(desk, 4) and opens(desk, 4, file=UNSEEN) and opens(desk, 4, file=LOOSE)


# --- which files ---------------------------------------------------------------------


def test_only_those_in_the_answers_the_task_shows(desk):
    [task] = start(desk, asks(approval()))
    shown = call(desk, 3, "GET", f"/{task.id}").json()["request"]["answers"]
    assert [a["key"] for a in shown] == ["days", "why", "proof"]
    assert [opens(desk, 3, file=f) for f in (PROOF, UNSEEN, LOOSE, ELSEWHERE)] == [True, False, False, False]
    found = listing(desk, 3).json()
    assert (found["total"], [f["id"] for f in found["items"]]) == (1, [PROOF])
    assert listing(desk, 3, submission=501).status_code in (403, 404)
    # without the response named, it's only their own uploads, as before
    assert ask(desk, 3, "").json()["total"] == 0


def test_an_answer_that_names_another_response_s_file_opens_nothing(desk):
    start(desk, asks(approval()))
    desk.submission.answers = {**desk.submission.answers, "3": [{"file_id": ELSEWHERE}, {"file_id": "x"}, "junk", None]}
    assert not opens(desk, 3, file=ELSEWHERE) and not opens(desk, 3)
    assert listing(desk, 3).json()["items"] == []


def test_after_retention_there_is_nothing_to_open(desk):
    start(desk, asks(approval()))
    desk.submission.answers = {}
    assert not opens(desk, 3)


# --- one organisation ----------------------------------------------------------------


@pytest.mark.parametrize("table, where", [
    ("files", f"id = {PROOF}"), ("workflow_tasks", "1"), ("workflow_instances", "1"), ("submissions", "id = 500"),
])
def test_everything_on_the_way_must_be_the_same_organisation_s(desk, table, where):
    start(desk, asks(approval()))
    assert opens(desk, 3)
    sql(desk, f"UPDATE {table} SET organisation_id = {OTHER} WHERE {where}")
    assert not opens(desk, 3)


def test_the_form_s_organisation_counts_too(desk):
    start(desk, asks(approval()))
    desk.form.organisation_id = OTHER
    assert not opens(desk, 3)


def test_another_organisation_s_people_open_nothing(desk):
    start(desk, asks(approval(HOLDS_HR)))
    # as if every id were shared: the same role and unit, and the task theirs
    desk.people[90].role_id, desk.people[90].unit_id = HR, 40
    for change in ("", "UPDATE workflow_tasks SET assignee_id = 90", "UPDATE workflow_tasks SET decided_by = 90"):
        if change:
            sql(desk, change)
        assert not opens(desk, 90, "workflows:read", "submissions:read")


def test_the_query_names_the_organisation_of_all_three():
    sent = []

    class Asked:
        def execute(self, stmt):
            sent.append(str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})))
            return self

        def all(self):
            return []

    assert tasks_repo.submission_tasks(Asked(), 500, ORG) == []
    [text] = sent
    for table in ("workflow_tasks", "workflow_instances", "submissions"):
        assert f"{table}.organisation_id = {ORG}" in text.split("WHERE", 1)[1]


def test_it_is_asked_in_the_caller_s_own_session(desk, monkeypatch):
    start(desk, asks(approval()))
    monkeypatch.setattr(database, "SystemSession", lambda: pytest.fail("a system session"))
    assert opens(desk, 3)


# --- who uploaded it ------------------------------------------------------------------


@pytest.mark.parametrize("anonymous", [True, False])
def test_only_the_uploader_is_told_who_uploaded_it(desk, anonymous):
    if anonymous:
        desk.form.settings = {"anonymous": True}
        desk.submission.user_id = desk.submission.employee = None
        # what an anonymous response keeps: only its sender's own token makes it
        desk.submission.respondent_key = behaviour.respondent_key(7, "employee", SENDER)
    desk.form.created_by = 4
    token = dict(organisation_id=ORG, unit_id=40)
    who = {
        "reviewer": employee_token(id=8, permissions=["submissions:read"], **token),
        "the form's author": employee_token(id=4, **token),
        "admin": employee_token(id=9, is_admin=True, **token),
        "platform admin": employee_token(id=9, is_platform_admin=True, is_admin=True, **token),
        "platform admin elsewhere": employee_token(id=9, organisation_id=OTHER, is_platform_admin=True),
    }
    for name, headers in who.items():
        one = desk.client.get(f"/files/{PROOF}", headers=headers)
        assert (one.status_code, one.json()["owner_employee_id"]) == (200, None), name
        if "elsewhere" in name:
            continue  # lists are of one's own organisation
        for query in (f"?attached_type=submission&attached_id=500", *(["?purpose=form_answer"] if "admin" in name else [])):
            listed = desk.client.get(f"/files{query}", headers=headers)
            assert listed.status_code == 200 and listed.json()["total"] >= 3, name
            assert {f["owner_employee_id"] for f in listed.json()["items"]} == {None}, name
    for answer in (ask(desk, SENDER, f"/{PROOF}").json(), *listing(desk, SENDER).json()["items"], *ask(desk, SENDER, "").json()["items"]):
        assert answer["owner_employee_id"] == SENDER


def test_every_way_to_answer_with_a_file_asks_who_is_reading():
    """An endpoint can't build one without naming the reader."""
    file = a_file(PROOF, 3)
    file.created_at = datetime(2026, 12, 26, tzinfo=timezone.utc)
    with pytest.raises(TypeError):
        controller.file_read(file)

    def told(actor):
        start = service.UploadStart(file, UploadTarget("PUT", "https://x", file.created_at), limits, None)
        read = controller._start_response(start, actor).file.owner_employee_id
        assert read == controller.file_read(file, actor).owner_employee_id
        return read

    limits = SimpleNamespace(image=ImagePolicy())
    assert told(EmployeePrincipal(id=SENDER, jti="", organisation_id=ORG)) == SENDER
    assert told(EmployeePrincipal(id=9, jti="", organisation_id=ORG, is_admin=True, is_platform_admin=True)) is None
    assert told(service.PublicActor(form_id=7, token="x" * 20)) is None
    # and nothing else in the app reads a file into its answer
    root = pathlib.Path(controller.__file__).parents[1]
    built = [p for p in root.rglob("*.py") if re.search(r"(?<!class )\bFileRead[.(]", p.read_text(encoding="utf-8"))]
    assert [p.relative_to(root).as_posix() for p in built] == ["files/controller.py"]


def test_the_uploader_keeps_their_own_id_through_an_upload(desk, monkeypatch):
    monkeypatch.setattr("modules.forms.repository.get_form", lambda db, form_id: desk.form)
    monkeypatch.setattr("modules.files.repository.limits_for", lambda db, *, organisation_id, purpose: (None, None))
    desk.submission.status = "in_progress"
    mine = signed(desk, SENDER)
    renamed = desk.client.patch(f"/files/{PROOF}", json={"name": "mine.pdf"}, headers=mine)
    replaced = desk.client.put(f"/files/{PROOF}/content", headers=mine,
                               json={"name": "b.pdf", "content_type": "application/pdf", "size": 5})
    assert renamed.status_code == replaced.status_code == 200, (renamed.text, replaced.text)
    assert renamed.json()["owner_employee_id"] == replaced.json()["file"]["owner_employee_id"] == SENDER


# --- what they learn, and what they can do ---------------------------------------------


@pytest.mark.parametrize("stored_without_a_name", [True, False])
def test_an_anonymous_response_s_file_does_not_say_who_sent_it(desk, stored_without_a_name):
    """Answered anonymously, and answered before the form became anonymous."""
    desk.form.settings = {"anonymous": True}
    if stored_without_a_name:
        desk.submission.user_id = desk.submission.employee = None
        desk.submission.respondent_key = "k" * 64
    start(desk, asks(approval(someone(3))))
    one, all_, link = ask(desk, 3, f"/{PROOF}"), listing(desk, 3), ask(desk, 3, f"/{PROOF}/link")
    assert one.status_code == all_.status_code == link.status_code == 200
    [listed] = all_.json()["items"]
    assert one.json() == listed and listed["owner_employee_id"] is None
    # exactly these, and the only one that could tell is empty
    assert set(listed) == {
        "id", "purpose", "name", "content_type", "size", "status", "width", "height", "processing", "has_thumbnail",
        "attached_type", "attached_id", "form_id", "field_id", "owner_employee_id", "created_at", "completed_at",
    }
    for answer in (one, all_):
        assert "org/10" not in answer.text and "f00d" not in answer.text
    assert set(link.json()) == {"url", "expires_at"}


def test_a_task_never_shows_the_uploader(desk):
    start(desk, asks(approval()))
    assert ask(desk, 3, f"/{PROOF}").json()["owner_employee_id"] is None
    assert [f["owner_employee_id"] for f in listing(desk, 3).json()["items"]] == [None]
    # the sender's own answer isn't changed by it
    assert ask(desk, SENDER, f"/{PROOF}").json()["owner_employee_id"] == SENDER


@pytest.mark.parametrize("method, path, body", [
    ("PATCH", "", {"name": "mine.pdf"}), ("DELETE", "", None), ("POST", "/complete", None),
    ("PUT", "/content", {"name": "b.pdf", "content_type": "application/pdf", "size": 5}),
])
def test_an_approver_only_looks(desk, method, path, body):
    start(desk, asks(approval()))
    assert opens(desk, 3)
    answer = desk.client.request(method, f"/files/{PROOF}{path}", json=body, headers=signed(desk, 3))
    assert (answer.status_code, answer.json()["error"]) == (404, "files.not_found")
    [row] = [f for f in desk.rows(StoredFile) if f.id == PROOF]
    assert (row.name, row.status, row.replacement, row.owner_employee_id) == ("proof.pdf", "ready", None, SENDER)
