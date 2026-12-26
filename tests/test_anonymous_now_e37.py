"""E3.7, decided on 26 Dec 2026: a form that is made anonymous hides who sent
its earlier responses too, somebody who is no longer asked no longer reads the
response, an anonymous file doesn't store who uploaded it, and nobody keeps a
copy of the API's answers."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from modules.auth.dto import EmployeePrincipal
from modules.customers import repository as customers_repo
from modules.files import repository as files_repo
from modules.files import service as files
from modules.notifications import service as notifications
from modules.results import export
from modules.submissions import handlers
from modules.submissions import repository as subs_repo
from modules.submissions import service as submissions
from modules.submissions.model import Submission
from tests.conftest import employee_token
from tests.test_task_files_e37 import PROOF, SENDER, a_file, desk  # noqa: F401  (desk is a fixture)
from tests.test_workflow_tasks_e35 import (  # noqa: F401  (office and world are fixtures)
    approval, asks, call, decide, make_anonymous, office, refused, someone, start, tasks, world,
)
from tests.workflow_world import ORG


def who(id, **more):
    return EmployeePrincipal(id=id, jti="t", organisation_id=ORG, unit_id=40, assigned_unit_ids=[40], permissions=[], **more)


# --- a form made anonymous later ------------------------------------------------------


def a_response(anonymous, type_="questionnaire"):
    form = SimpleNamespace(type=type_, settings={"anonymous": anonymous})
    person = SimpleNamespace(username="ada", first_name="Ada", last_name="Lovelace", email="ada@x.test")
    return SimpleNamespace(
        user_id=SENDER, customer_id=None, contact={"email": "ada@x.test"}, respondent_key=None, form=form,
        employee=person, customer=None,
    )


@pytest.mark.parametrize("anonymous, type_, expected", [
    (False, "questionnaire", False), (True, "questionnaire", True),
    (True, "exam", False),  # an exam's results belong to who took it
])
def test_an_earlier_response_is_anonymous_once_its_form_is(anonymous, type_, expected):
    assert submissions.is_anonymous_now(a_response(anonymous, type_)) is expected


@pytest.mark.parametrize("owner", [False, True])
def test_the_list_and_the_detail_name_nobody_but_to_the_sender(owner):
    read = SimpleNamespace(user_id=SENDER, customer_id=5, submitter_name="ada", anonymous=None)
    submissions._hide_sender(read, a_response(True), owner=owner)
    assert read.anonymous is True
    assert (read.user_id, read.customer_id, read.submitter_name) == ((SENDER, 5, "ada") if owner else (None, None, None))
    named = SimpleNamespace(user_id=SENDER, customer_id=None, submitter_name="ada", anonymous=None)
    submissions._hide_sender(named, a_response(False), owner=False)
    assert (named.anonymous, named.user_id, named.submitter_name) == (False, SENDER, "ada")


@pytest.mark.parametrize("anonymous", [False, True])
def test_the_message_about_a_response_names_them_only_while_the_form_does(monkeypatch, anonymous):
    response = a_response(anonymous)
    response.id = 500
    response.form.settings["notify"] = {"employee_ids": [3], "channels": ["in_app"]}
    response.form.name, response.form.organisation_id = "Leave", ORG
    sent = {}
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, id: response)
    monkeypatch.setattr(notifications, "notify", lambda db, **kw: sent.update(kw))
    handlers.notify_on_response(None, SimpleNamespace(payload={"submission_id": 500}))
    assert ("ada" in str(sent)) is not anonymous
    assert sent["template"].endswith("_anonymous") is anonymous


@pytest.mark.parametrize("anonymous", [False, True])
def test_the_export_names_them_only_while_the_form_does(monkeypatch, anonymous):
    monkeypatch.setattr("modules.results.service.duration_of", lambda s: 60)
    monkeypatch.setattr(submissions, "_score_is_final", lambda s: False)
    response = a_response(anonymous)
    for name in ("started_at", "submitted_at", "scores", "answers", "hidden_fields", "score", "subject_employee",
                 "subject_unit", "form_version_id"):
        setattr(response, name, None)
    response.id, response.status = 500, "submitted"
    form = response.form
    form.current_version_id = 1
    _, row = export._rows(form, [], [response], locale="en", question_keys=None)
    assert ("ada" in str(row).lower()) is not anonymous


def written(stmt):
    return str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def test_a_search_by_name_does_not_find_them():
    args = dict(form_id=7, customer_id=None, user_id=None, organisation_id=None, status_in=None)
    searched = written(subs_repo._apply_filters(select(Submission.id), **args, submitter_search="ada"))
    assert "NOT IN (SELECT forms.id" in searched and "'anonymous'" in searched and "'questionnaire'" in searched
    # and without one they are listed, as anonymous
    assert "anonymous" not in written(subs_repo._apply_filters(select(Submission.id), **args))


def test_a_customer_s_page_counts_none_of_them():
    seen = []
    db = SimpleNamespace(execute=lambda stmt: seen.append(written(stmt)) or SimpleNamespace(all=lambda: []))
    assert customers_repo.response_stats(db, [5]) == {}
    assert "NOT IN (SELECT forms.id" in seen[0]


# --- no longer asked -------------------------------------------------------------------


def test_who_is_no_longer_asked_reads_nothing_of_it(desk):  # noqa: F811
    first, second = start(desk, asks(approval(someone(3), someone(4), mode="any")))
    assert call(desk, 4, "GET", f"/{second.id}").status_code == 200
    assert decide(desk, 3, first.id).status_code == 200
    assert tasks(desk)[1].status == "cancelled"
    refused(call(desk, 4, "GET", f"/{second.id}"), 404, "not_found")
    refused(call(desk, 4, "GET", f"/{second.id}/history"), 404, "not_found")
    assert desk.client.get(f"/files/{PROOF}", headers=employee_token(id=4, organisation_id=ORG)).status_code == 404
    # with the page still open they are told why, and who decided still reads it
    refused(decide(desk, 4, second.id), 409, "closed")
    assert call(desk, 3, "GET", f"/{first.id}").status_code == 200


# --- an anonymous file -----------------------------------------------------------------


def test_only_the_sender_s_own_token_opens_an_anonymous_file():
    file = a_file(PROOF, 3)
    file.owner_employee_id, file.owner_token_hash = None, files.sender_hash(7, "employee", SENDER)
    assert files._is_owner(file, who(SENDER))
    assert not files._is_owner(file, who(3)) and not files._is_owner(file, who(3, is_admin=True))
    assert str(SENDER) != file.owner_token_hash and files.sender_hash(8, "employee", SENDER) != file.owner_token_hash
    # nor does the stand-in work as a respondent's token
    assert not files._is_owner(file, files.PublicActor(form_id=7, token=file.owner_token_hash))
    file.owner_token_hash = None
    assert not files._is_owner(file, who(SENDER))


@pytest.mark.parametrize("anonymous", [False, True])
def test_an_upload_to_an_anonymous_form_does_not_store_who(monkeypatch, anonymous):
    form = SimpleNamespace(id=7, organisation_id=ORG, type="questionnaire", settings={"anonymous": anonymous})
    kept = []
    monkeypatch.setattr(files, "_file_question", lambda *a: (form, None))
    monkeypatch.setattr(files, "_limits", lambda db, **kw: None)
    monkeypatch.setattr(files, "_check_limits", lambda *a, **kw: None)
    monkeypatch.setattr(files, "_signed_upload", lambda *a: None)
    monkeypatch.setattr(files_repo, "add_file", lambda db, file: kept.append(file) or file)
    db = SimpleNamespace(commit=lambda: None, refresh=lambda file: None)
    files.add(db, actor=who(SENDER), purpose="form_answer", name="a.pdf", content_type="application/pdf", size=5,
              form_id=7, field_id=3)
    [file] = kept
    assert file.owner_employee_id == (None if anonymous else SENDER)
    assert files._is_owner(file, who(SENDER)) and not files._is_owner(file, who(3))


# --- no copies -------------------------------------------------------------------------


def test_no_answer_of_the_api_is_kept(client):
    for path in ("/workflow-tasks", "/nothing-here"):
        assert client.get(path).headers["cache-control"] == "no-store"
