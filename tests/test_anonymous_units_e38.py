"""E3.8: a response whose sender may not be told never gives away the unit it
counts under, on the results page or in the submissions list: not as a group,
a filter or an option. Who may see the response is still decided by that unit.

The queries run on SQLite here, over a few responses to compare with."""

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import main
from db import get_db
from modules.forms import repository as forms_repo
from modules.results import repository as results_repo
from modules.results import service as results_service
from modules.submissions import repository as subs_repo
from modules.submissions.model import Submission
from modules.units import repository as units_repo
from tests.conftest import employee_token, make_form

ORG = 10
ADMIN = employee_token(id=90, organisation_id=ORG, is_admin=True, permissions=["submissions:read"])
MANAGER = employee_token(id=91, organisation_id=ORG, permissions=["submissions:read"], unit_id=31, assigned_unit_ids=[31, 33])
NO_UNIT = employee_token(id=92, organisation_id=ORG, permissions=["submissions:read"])

# id: (form, user, key, anonymised, subject unit, the unit on its rows); 7 is an
# ordinary form, 8 one that was made anonymous after it was answered
RESPONSES = {
    1: (7, 5, None, None, None, 31),
    2: (7, 6, None, None, None, 32),
    3: (7, 5, None, None, 40, 40),
    4: (7, None, "key", None, None, 31),  # anonymous
    5: (7, None, "key", None, 33, 33),  # anonymous, about unit 33
    6: (7, None, None, "2026-12-01", None, 31),  # anonymised by retention
    7: (7, 9, None, None, None, None),  # its rows have no unit; its sender is in 31 now
    11: (8, 5, None, None, None, 31),
    12: (8, 6, None, None, 33, 33),
}
HIDDEN = {4, 6, 11}
UNITS = {30: ("Region", "department", None), 31: ("Cairo", "branch", 30), 32: ("Giza", "branch", 30),
         33: ("Desk", "team", 31), 40: ("Alex", "branch", None)}


@pytest.fixture(scope="module")
def engine():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    event.listen(engine, "connect", lambda c, _: c.create_function(
        "json_typeof", 1, lambda v: None if v is None else "null" if v == "null" else "object"))
    with engine.begin() as c:
        run = c.exec_driver_sql
        run("CREATE TABLE forms (id, organisation_id, type, settings, created_by)")
        run("CREATE TABLE submissions (id, organisation_id, form_id, user_id, customer_id, contact, respondent_key, "
            "anonymised_at, subject_unit_id, subject_employee_id, status, started_at, submitted_at)")
        run("CREATE TABLE submission_values (id INTEGER PRIMARY KEY, submission_id, organisation_id, form_id, unit_id, "
            "question_key, value_number)")
        run("CREATE TABLE employees (id, organisation_id, unit_id, first_name, last_name)")
        run("CREATE TABLE units (id, organisation_id, name, type, parent_unit_id, external_id, contact_info, is_active, latitude, longitude, "
            "head_employee_id)")
        run("INSERT INTO forms VALUES (7, 10, 'questionnaire', '{}', 1), (8, 10, 'questionnaire', '{\"anonymous\": true}', 1)")
        run("INSERT INTO employees VALUES (5, 10, 31, 'A', 'B'), (6, 10, 32, 'C', 'D'), (9, 10, 31, 'E', 'F')")
        for i, (name, type_, parent) in UNITS.items():
            run("INSERT INTO units (id, organisation_id, name, type, parent_unit_id) VALUES (?, 10, ?, ?, ?)",
                (i, name, type_, parent))
        for i, (form, user, key, cleared, subject, unit) in RESPONSES.items():
            run("INSERT INTO submissions VALUES (?, 10, ?, ?, NULL, 'null', ?, ?, ?, NULL, 'submitted', '2026-01-01', "
                "'2026-01-01')", (i, form, user, key, cleared, subject))
            for question in ("a", "b"):
                run("INSERT INTO submission_values (submission_id, organisation_id, form_id, unit_id, question_key, "
                    "value_number) VALUES (?, 10, ?, ?, ?, 1)", (i, form, unit, question))
    return engine


@pytest.fixture
def forms(monkeypatch):
    forms = {i: make_form(id=i, organisation_id=ORG, type="questionnaire", settings={"anonymous": i == 8}) for i in (7, 8)}
    monkeypatch.setattr(forms_repo, "get_form", lambda db, form_id: forms.get(form_id))
    return forms


@pytest.fixture
def live(client, engine, forms):
    """The API over those responses."""
    with Session(engine) as session:
        main.app.dependency_overrides[get_db] = lambda: session
        yield client


def ids(engine, conditions) -> set[int]:
    with engine.connect() as c:
        return set(c.scalars(select(Submission.id).where(*conditions)))


def by_unit(client, token, form_id=7, **filters) -> dict:
    """{unit: how many responses}, as POST /results/query groups them."""
    res = client.post("/results/query", headers=token, json={
        "form_id": form_id, "group_by": ["unit_id"], "measures": ["submissions"], "filters": filters})
    assert res.status_code == 200, res.text
    return {row["unit_id"]: row["submissions"] for row in res.json()["rows"]}


def total(client, token, form_id=7, **filters) -> int:
    res = client.post("/results/query", headers=token, json={
        "form_id": form_id, "group_by": ["form_id"], "measures": ["submissions"], "filters": filters})
    return sum(row["submissions"] for row in res.json()["rows"])


# --- POST /results/query -----------------------------------------------------------


def test_a_hidden_sender_s_unit_is_no_group(live):
    # 4 and 6 are among those of no unit, with 7
    assert by_unit(live, ADMIN) == {31: 1, 32: 1, 33: 1, 40: 1, None: 3}
    assert by_unit(live, ADMIN, form_id=8) == {33: 1, None: 1}
    # answers are counted per question as before
    res = live.post("/results/query", headers=ADMIN, json={"form_id": 7, "group_by": ["unit_id", "question_key"],
                                                          "measures": ["count"], "filters": {"unit_ids": [33]}})
    assert res.json()["rows"] == [{"unit_id": 33, "question_key": q, "count": 1} for q in "ab"]


@pytest.mark.parametrize("name", ["unit_ids", "branch_ids"])
def test_a_filter_does_not_find_a_response_by_its_hidden_sender_s_unit(live, name):
    for token in (ADMIN, MANAGER):
        assert by_unit(live, token, **{name: [31]}) == {31: 1}
        assert by_unit(live, token, **{name: [31, 33]}) == {31: 1, 33: 1}
        assert by_unit(live, token, form_id=8, **{name: [31, 33]}) == {33: 1}
        # nor by leaving every other unit out
        assert total(live, token, **{name: [30, 31, 32, 33, 40]}) == (4 if token is ADMIN else 2)


def test_a_manager_still_sees_what_counts_under_their_units(live):
    # 1, 4, 5, 6 of form 7 and both of form 8, as always
    assert total(live, MANAGER) == 4 and total(live, MANAGER, form_id=8) == 2
    assert by_unit(live, MANAGER) == {31: 1, 33: 1, None: 2}
    # another unit is still out of reach, whatever they ask for
    assert by_unit(live, MANAGER, unit_ids=[31, 32, 40]) == {31: 1}
    assert by_unit(live, MANAGER, unit_ids=[32]) == {}


def test_without_a_unit_there_is_nothing(live):
    assert by_unit(live, NO_UNIT) == {} and by_unit(live, NO_UNIT, unit_ids=[31]) == {}
    options = live.get("/results/forms/7/filter-options", headers=NO_UNIT).json()
    assert options == {"units": [], "branches": [], "employees": []}


# --- GET /results/forms/{id}/filter-options ----------------------------------------


def names(client, token, form_id):
    body = client.get(f"/results/forms/{form_id}/filter-options", headers=token).json()
    return {u["name"] for u in body["units"]}, {b["name"] for b in body["branches"]}


def test_a_hidden_sender_s_unit_is_no_option(live):
    # of form 8 one response is about Desk, under Cairo, under Region; Cairo is not offered as a branch
    assert names(live, ADMIN, 8) == ({"Desk", "Cairo", "Region"}, set())
    assert names(live, MANAGER, 8) == ({"Desk", "Cairo"}, set())
    # named senders' units are, as before
    assert names(live, ADMIN, 7) == ({"Desk", "Cairo", "Region", "Giza", "Alex"}, {"Cairo", "Giza", "Alex"})


def test_a_form_of_hidden_senders_alone_offers_no_units(engine, live):
    with engine.begin() as c:
        c.exec_driver_sql("UPDATE submissions SET subject_unit_id = NULL WHERE id = 12")
    try:
        assert names(live, ADMIN, 8) == (set(), set()) == names(live, MANAGER, 8)
    finally:
        with engine.begin() as c:
            c.exec_driver_sql("UPDATE submissions SET subject_unit_id = 33 WHERE id = 12")


# --- /results/summary, /overview, /export ------------------------------------------


@pytest.fixture
def sent(client, forms, monkeypatch):
    """What /summary, /overview and /export ask the repository for."""
    seen = SimpleNamespace(answers=[], conditions=[])
    for name, empty in (("aggregate", ([], False)), ("grid_counts", []), ("latest_texts", {}), ("json_answers", {})):
        monkeypatch.setattr(results_repo, name, lambda db, _empty=empty, **kw: seen.answers.append(kw) or _empty)
    monkeypatch.setattr(results_repo, "overview", lambda db, **kw: seen.conditions.append(kw["conditions"]) or {})
    monkeypatch.setattr(results_repo, "count_submissions", lambda db, **kw: seen.conditions.append(kw["conditions"]) or 0)
    monkeypatch.setattr(results_repo, "submissions_after", lambda db, **kw: seen.conditions.append(kw["conditions"]) or [])
    monkeypatch.setattr(forms_repo, "list_versions", lambda db, form_id: [forms[form_id].current_version])
    return seen


def ask(client, path, token, form_id=7, **filters):
    body = {"form_id": form_id, "filters": filters, **({"format": "csv"} if path == "export" else {})}
    res = client.post(f"/results/{path}", headers=token, json=body)
    assert res.status_code == 200, res.text


@pytest.mark.parametrize("path", ["overview", "export"])
def test_the_overview_and_the_export_filter_by_the_unit_shown(client, engine, sent, path):
    def found(token, **filters):
        sent.conditions.clear()
        ask(client, path, token, **filters)
        assert len(sent.conditions) == (2 if path == "export" else 1)
        [one] = {frozenset(ids(engine, [Submission.form_id == 7, *c])) for c in sent.conditions}
        return one

    for name in ("unit_ids", "branch_ids"):
        # 7 has no unit on its rows, and counts under its sender's now
        assert found(ADMIN, **{name: [31]}) == found(MANAGER, **{name: [31]}) == {1, 7}
        assert found(MANAGER, **{name: [31, 32, 33]}) == {1, 5, 7}
    # what they may see hasn't changed
    assert found(MANAGER) == {1, 4, 5, 6, 7} and found(ADMIN) == {1, 2, 3, 4, 5, 6, 7}
    sent.conditions.clear()
    ask(client, path, NO_UNIT, unit_ids=[31])
    ask(client, path, NO_UNIT)
    assert sent.conditions == []


def test_the_summary_filters_by_the_unit_shown(client, engine, sent):
    ask(client, "summary", MANAGER, unit_ids=[31, 40])
    assert sent.answers and all((a["unit_ids"], a["asked_unit_ids"]) == ([31, 33], [31, 40]) for a in sent.answers)
    ask(client, "summary", ADMIN, branch_ids=[31])
    assert (sent.answers[-1]["unit_ids"], sent.answers[-1]["asked_unit_ids"]) == (None, [31])
    # every query over answers has these conditions
    for limit, asked, expected in (([31, 33], [31, 40], {1}), (None, [31], {1}), ([31, 33], None, {1, 4, 5, 6})):
        conditions = results_repo._value_conditions(
            organisation_id=ORG, form_id=7, unit_ids=limit, asked_unit_ids=asked)
        with engine.connect() as c:
            assert set(c.scalars(select(results_repo.SV.submission_id).where(*conditions))) == expected
    sent.answers.clear()
    ask(client, "summary", NO_UNIT)
    assert sent.answers == []


# --- GET /submissions --------------------------------------------------------------


def test_the_submissions_list_filters_by_the_unit_shown(client, engine, forms, monkeypatch):
    sent = []
    monkeypatch.setattr(subs_repo, "list_submissions", lambda db, **kw: sent.append(kw["conditions"]) or [])
    monkeypatch.setattr(subs_repo, "count_submissions", lambda db, **kw: sent.append(kw["conditions"]) or 0)
    monkeypatch.setattr(units_repo, "descendants_in_organisation",
                        lambda db, roots, org: set(roots) | ({33} if 31 in roots else set()))

    def found(token, query=""):
        sent.clear()
        assert client.get(f"/submissions?{query}", headers=token).status_code == 200
        page, count = (ids(engine, conditions) for conditions in sent)
        assert page == count
        return page

    assert found(ADMIN, "unit_id=31") == found(MANAGER, "unit_id=31") == {1, 5, 7, 12}
    assert found(ADMIN, "branch_id=31") == found(MANAGER, "branch_id=31") == {1, 7}
    assert found(MANAGER) == {1, 4, 5, 6, 7, 11, 12}
    assert found(NO_UNIT) == found(NO_UNIT, "unit_id=31") == set()


# --- nothing else changes ----------------------------------------------------------


def test_a_named_response_is_counted_filtered_and_grouped_as_before(engine):
    """The unit shown is the counted one for everyone who may be told."""
    named = [Submission.id.not_in(HIDDEN | {5, 12})]
    with engine.connect() as c:
        shown = dict(c.execute(select(Submission.id, results_repo.shown_unit()).where(*named)).all())
        counted = dict(c.execute(select(Submission.id, results_repo._counted_unit()).where(*named)).all())
    assert shown == counted == {1: 31, 2: 32, 3: 40, 7: 31}


def test_no_response_can_be_in_no_units():
    units = results_service.Units
    assert [units(*u).none for u in (
        (None, None), (None, {1}), (None, set()), ({1}, None), (set(), None), ({1}, {1, 2}), ({1}, {2}), (set(), {1}),
    )] == [False, False, True, False, True, False, True, True]


# --- workflows ------------------------------------------------------------------------


@pytest.mark.parametrize("anonymised, subject, expected", [
    (False, None, 31),  # a named response: the unit it counts under
    (True, None, None),  # its own unit isn't told any more
    (True, 32, 32),  # the unit it is about still is
])
def test_a_workflow_is_not_told_the_unit_of_an_anonymised_response(monkeypatch, anonymised, subject, expected):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from modules.workflows import context

    monkeypatch.setattr(context, "as_answered", lambda s: SimpleNamespace(fields=[]))
    monkeypatch.setattr(context, "is_anonymous", lambda s: False)
    monkeypatch.setattr(context, "_score", lambda s: None)
    monkeypatch.setattr(context.submissions_service, "counted_unit", lambda db, s: s.subject_unit_id or 31)
    monkeypatch.setattr(context.units_repository, "get_unit",
                        lambda db, i: SimpleNamespace(id=i, name="U", type="branch", organisation_id=10))
    monkeypatch.setattr(context.calendars_service, "for_unit", lambda db, o, u: None)
    monkeypatch.setattr(context.calendars_service, "rule_data", lambda c: {})
    response = SimpleNamespace(
        id=1, answers={}, employee=None, hidden_fields={}, status="submitted", attempt_number=1,
        subject_employee_id=None, subject_unit_id=subject,
        anonymised_at=datetime.now(timezone.utc) if anonymised else None,
    )
    assert context.build(None, response, organisation_id=10)["unit"]["id"] == expected
