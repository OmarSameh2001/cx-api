"""E2.7: the results overview, question tags with NPS, CSAT and CES, filters,
the CSV and Excel export, timed public responses, and the submissions list."""

import csv
import io
from datetime import datetime, timedelta, timezone

import pytest
from openpyxl import load_workbook
from sqlalchemy.dialects import postgresql

from modules.audit.model import AuditEvent
from modules.customers import repository as customers_repo
from modules.customers.model import Customer
from modules.employees.model import Employee
from modules.forms import behaviour
from modules.forms import repository as forms_repo
from modules.forms import service as forms_service
from modules.forms.dto import FormFieldCreate
from modules.forms.model import FormField
from modules.results import repository as results_repo
from modules.results import service as results_service
from modules.submissions import repository as subs_repo
from modules.submissions.model import Submission
from modules.units import repository as units_repo
from modules.units.model import Unit
from tests.conftest import employee_token, make_form, make_submission, republish

START = datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc)
ADMIN = employee_token(id=9, is_admin=True)
CREATOR = employee_token(id=1)
REVIEWER = employee_token(id=5, permissions=["submissions:read"], unit_id=31, assigned_unit_ids=[31, 32])
OTHER_ORG = employee_token(id=80, organisation_id=20, is_admin=True)
NOBODY = employee_token(id=6)


def question(id, type, **kw):
    data = dict(id=id, key=f"k{id}", question=f"{type} {id}", type=type, options=None, right_answer=None, order=id,
                is_required=False, score_weight=0.0, section_id=None)
    return FormField(**{**data, **kw})


@pytest.fixture
def form(monkeypatch):
    form = make_form(published=False, type="questionnaire", sections=None, max_attempts=None, time_limit_minutes=None)
    form.fields = [
        question(1, "nps", tags=["nps"]),
        question(2, "scale", tags=["csat"], config={"min": 1, "max": 5}),
        question(3, "rating", tags=["ces"], config={"levels": 7}),
        question(4, "long_text", tags=["staff"]),
    ]
    republish(form)
    versions = [form.current_version]
    monkeypatch.setattr(forms_repo, "get_form", lambda db, fid: form if fid == 7 else None)
    monkeypatch.setattr(forms_repo, "get_form_by_token", lambda db, t: form if t == "tok" else None)
    monkeypatch.setattr(forms_repo, "list_versions", lambda db, fid: list(versions))
    form.test_versions = versions
    return form


def sql(conditions) -> str:
    return " AND ".join(
        str(c.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})) for c in conditions
    )


@pytest.fixture
def overview(monkeypatch):
    calls = []
    row = {"in_progress": 2, "submitted": 5, "late": 1, "expired": 2, "scored": 4, "avg_score": 82.5,
           "timed": 3, "avg_seconds": 61.5, "median_seconds": 40.0}

    def run(db, **kw):
        calls.append(kw)
        return row

    monkeypatch.setattr(results_repo, "overview", run)
    monkeypatch.setattr(results_repo, "aggregate", lambda db, **kw: ([], False))
    return calls


def post(client, headers, path="overview", **body):
    return client.post(f"/results/{path}", headers=headers, json={"form_id": 7, **body})


# ── the overview (T2.7.1) ───────────────────────────────────────────────────

def test_the_overview_counts_attempts_and_averages(client, form, overview):
    body = post(client, ADMIN).json()
    assert body["scope"] == "organisation"
    assert body["started"] == 10 and body["responses"] == 6
    assert body["completion_rate"] == 60.0
    assert body["by_status"] == {"in_progress": 2, "submitted": 5, "late": 1, "expired": 2}
    assert body["scored_responses"] == 4 and body["average_score"] == 82.5
    assert body["timed_responses"] == 3 and body["average_seconds"] == 61.5 and body["median_seconds"] == 40.0
    assert overview[0]["organisation_id"] == 10 and overview[0]["form_id"] == 7


def test_an_empty_form_has_no_rates(client, form, overview, monkeypatch):
    monkeypatch.setattr(results_repo, "overview", lambda db, **kw: {})
    body = post(client, ADMIN).json()
    assert body["started"] == 0 and body["completion_rate"] is None and body["average_score"] is None


def test_a_status_filter_has_no_completion_rate(client, form, overview):
    assert post(client, ADMIN, filters={"statuses": ["submitted"]}).json()["completion_rate"] is None


@pytest.mark.parametrize("path", ["overview", "summary", "export"])
def test_results_stay_in_the_organisation_and_with_reviewers(client, form, overview, path):
    res = post(client, OTHER_ORG, path)
    assert res.status_code == 404 and res.json()["error"] == "forms.not_found"
    res = post(client, NOBODY, path)
    assert res.status_code == 403 and res.json()["error"] == "results.view_denied"
    assert client.post(f"/results/{path}", json={"form_id": 7}).status_code == 401
    assert overview == []


def test_filter_options_stay_in_the_organisation(client, form):
    url = "/results/forms/7/filter-options"
    assert client.get(url, headers=OTHER_ORG).status_code == 404
    assert client.get(url, headers=NOBODY).status_code == 403
    assert client.get(url).status_code == 401


def test_a_unit_reviewer_sees_their_units_only(client, form, overview):
    assert post(client, REVIEWER).json()["scope"] == "units"
    where = sql(overview[0]["conditions"])
    assert "IN (31, 32)" in where
    # nothing of theirs left: nothing is queried
    overview.clear()
    body = post(client, REVIEWER, filters={"unit_ids": [99]}).json()
    assert body["responses"] == 0 and overview == []


# ── filters (T2.7.4) ────────────────────────────────────────────────────────

def test_every_filter_reaches_the_query(client, form, overview):
    res = post(client, ADMIN, filters={
        "branch_ids": [31], "subject_employee_ids": [3], "statuses": ["late"], "min_score": 10, "max_score": 60,
        "submitted_from": "2026-01-01T00:00:00Z", "submitted_to": "2026-02-01T00:00:00Z",
    })
    assert res.status_code == 200, res.text
    where = sql(overview[0]["conditions"])
    assert "IN (31)" in where and "subject_employee_id IN (3)" in where and "status IN ('late')" in where
    assert "score >= 10" in where and "score <= 60" in where
    assert "coalesce(submissions.submitted_at, submissions.started_at) >= " in where
    # a score range leaves out responses whose score means nothing yet
    assert "'scored'" in where and "'pending'" in where


def test_a_unit_with_those_under_it_is_expanded_inside_the_organisation(client, form, overview, monkeypatch):
    asked = []

    def descendants(db, roots, organisation_id):
        asked.append((roots, organisation_id))
        return {30, 31, 32}

    monkeypatch.setattr(units_repo, "descendants_in_organisation", descendants)
    post(client, ADMIN, filters={"unit_ids": [30], "include_sub_units": True, "branch_ids": [32, 77]})
    assert asked == [([30], 10)]
    assert "IN (32)" in sql(overview[0]["conditions"])


def test_the_answers_of_the_summary_are_filtered_too():
    where = sql(results_repo._value_conditions(
        organisation_id=10, form_id=7, statuses=["submitted"], min_score=50, unit_ids=[1],
    ))
    assert "submission_values.organisation_id = 10" in where
    assert "submission_id IN (SELECT submissions.id" in where and "score >= 50" in where


@pytest.mark.parametrize("filters", [
    {"min_score": 60, "max_score": 50}, {"min_score": -1}, {"max_score": 101}, {"statuses": ["deleted"]},
    {"submitted_from": "2026-02-01T00:00:00", "submitted_to": "2026-01-01T00:00:00Z"},
])
def test_bad_filters_are_refused(client, form, overview, filters):
    assert post(client, ADMIN, filters=filters).status_code == 422
    assert overview == []


def test_filter_options_offer_what_the_responses_are_about(client, form, monkeypatch):
    units = [
        Unit(id=30, name="Region", type="department", organisation_id=10, parent_unit_id=None),
        Unit(id=31, name="Cairo", type="branch", organisation_id=10, parent_unit_id=30),
        Unit(id=40, name="Unused", type="branch", organisation_id=10, parent_unit_id=None),
    ]
    asked = []

    def subjects(db, **kw):
        asked.append(kw)
        return {31}, [(3, "Sara Ali")]

    monkeypatch.setattr(results_repo, "subjects_of_form", subjects)
    monkeypatch.setattr(results_repo, "units_of_organisation", lambda db, *, organisation_id: units)
    body = client.get("/results/forms/7/filter-options", headers=ADMIN).json()
    assert [u["id"] for u in body["units"]] == [30, 31]
    assert [u["id"] for u in body["branches"]] == [31]
    assert body["employees"] == [{"id": 3, "name": "Sara Ali"}]
    assert asked[0]["organisation_id"] == 10 and asked[0]["conditions"] == []
    # a unit reviewer isn't told about units above theirs
    body = client.get("/results/forms/7/filter-options", headers=REVIEWER).json()
    assert [u["id"] for u in body["units"]] == [31]
    assert "IN (31, 32)" in sql(asked[1]["conditions"])


# ── tags and metrics (T2.7.3) ───────────────────────────────────────────────

def test_tags_are_tidied():
    f = FormFieldCreate(question="Q", type="nps", tags=["  NPS ", "nps", "الفرع", "my  tag", ""])
    assert f.tags == ["nps", "الفرع", "my tag"]
    assert FormFieldCreate(question="Q", type="text", tags=[]).tags is None
    assert FormFieldCreate(question="H", type="heading", tags=["staff"]).tags is None


@pytest.mark.parametrize("payload", [
    {"type": "text", "tags": ["nps"]},
    {"type": "scale", "tags": ["nps"]},  # 1 to 5
    {"type": "nps", "tags": ["csat"]},
    {"type": "boolean", "tags": ["ces"]},
    {"type": "text", "tags": ["x" * 33]},
    {"type": "text", "tags": ["<b>"]},
    {"type": "text", "tags": [str(i) for i in range(11)]},
])
def test_tags_that_do_not_fit_are_refused(payload):
    with pytest.raises(ValueError):
        FormFieldCreate(question="Q", **payload)


def test_a_zero_to_ten_scale_can_measure_nps():
    assert FormFieldCreate(question="Q", type="scale", config={"min": 0, "max": 10}, tags=["nps"]).tags == ["nps"]


def test_tags_are_published_but_never_shown_to_respondents(client, form):
    assert form.current_version.snapshot["fields"][0]["tags"] == ["nps"]
    body = client.get("/public/forms/tok").json()
    assert body["fields"] and all("tags" not in f for f in body["fields"])


def test_versions_from_before_tags_have_no_unpublished_changes(form):
    for f in form.fields:
        f.tags = None
    republish(form)
    for f in form.current_version.snapshot["fields"]:
        del f["tags"]
    assert forms_service.has_unpublished_changes(form) is False
    form.fields[0].tags = ["nps"]
    assert forms_service.has_unpublished_changes(form) is True
    questions, _ = forms_service._diff(form.current_version.snapshot, forms_service.snapshot_of(form))
    assert [(c.ref, c.changes) for c in questions.changed] == [("k1", ["tags"])]


def test_an_existing_question_sent_without_tags_keeps_them():
    [kept] = forms_service._field_rows([FormFieldCreate(id=1, question="Q", type="nps")])
    [cleared] = forms_service._field_rows([FormFieldCreate(id=1, question="Q", type="nps", tags=None)])
    assert "tags" not in kept and cleared["tags"] is None


def counted(monkeypatch, rows):
    calls = []

    def aggregate(db, **kw):
        calls.append(kw)
        return [dict(zip(("question_key", "form_version_id", "value", "count"), r)) for r in rows], False

    monkeypatch.setattr(results_repo, "aggregate", aggregate)
    return calls


def test_metrics_come_from_tagged_questions(client, form, overview, monkeypatch):
    calls = counted(monkeypatch, [
        ("k1", 701, "10", 6), ("k1", 701, "8", 2), ("k1", 701, "3", 2),
        ("k2", 701, "5", 3), ("k2", 701, "4", 1), ("k2", 701, "3", 4), ("k2", 701, "na", 5),
        ("k3", 701, "7", 1), ("k3", 701, "4", 1), ("k3", 701, "1", 2),
    ])
    m = post(client, ADMIN).json()["metrics"]
    assert m["nps"] == {"questions": 1, "answers": 10, "promoters": 6, "passives": 2, "detractors": 2, "score": 40.0}
    # "not applicable" isn't an answer
    assert m["csat"] == {"questions": 1, "answers": 8, "satisfied": 4, "score": 50.0}
    # 7 -> 1, 4 -> 0.5, 1 -> 0: the average on 1-7 is 1 + 6 * 1.5/4
    assert m["ces"] == {"questions": 1, "answers": 4, "easy": 1, "score": 3.25, "easy_percent": 25.0}
    assert calls[0]["organisation_id"] == 10 and calls[0]["form_id"] == 7
    assert calls[0]["question_keys"] == ["k1", "k2", "k3"]


def test_without_tagged_questions_there_are_no_metrics(client, form, overview, monkeypatch):
    for f in form.fields:
        f.tags = None
    form.test_versions[:] = [republish(form)]
    calls = counted(monkeypatch, [])
    assert post(client, ADMIN).json()["metrics"] == {"nps": None, "csat": None, "ces": None}
    assert calls == []


def test_each_answer_is_read_on_the_scale_of_its_version(client, form, overview, monkeypatch):
    old = form.current_version
    form.fields[1].config = {"min": 1, "max": 10}
    form.test_versions[:] = [republish(form), old]
    counted(monkeypatch, [("k2", 701, "5", 1), ("k2", 702, "5", 1), ("k2", 702, "9", 1)])
    # 5 of 5 and 9 of 10 are satisfied; 5 of 10 isn't
    assert post(client, ADMIN).json()["metrics"]["csat"]["satisfied"] == 2


def test_tagging_a_question_covers_the_answers_it_already_got(client, form, overview, monkeypatch):
    form.fields[1].tags = None
    old = republish(form)
    form.fields[1].tags = ["csat"]
    form.test_versions[:] = [republish(form), old]
    counted(monkeypatch, [("k2", old.id, "5", 2)])
    assert post(client, ADMIN).json()["metrics"]["csat"]["answers"] == 2


def test_a_removed_question_keeps_counting_and_a_draft_change_does_not(client, form, overview, monkeypatch):
    old = form.current_version
    form.fields = [f for f in form.fields if f.id != 2]
    form.test_versions[:] = [republish(form), old]
    form.fields[0].tags = None  # not published
    counted(monkeypatch, [("k1", 701, "10", 1), ("k2", 701, "5", 2)])
    m = post(client, ADMIN).json()["metrics"]
    assert m["csat"]["answers"] == 2 and m["nps"]["answers"] == 1


def test_a_reversed_question_is_read_from_the_other_end(client, form, overview, monkeypatch):
    form.fields[2].scoring = {"reverse": True}
    form.test_versions[:] = [republish(form)]
    counted(monkeypatch, [("k3", 702, "1", 1), ("k3", 702, "7", 1)])
    assert post(client, ADMIN).json()["metrics"]["ces"]["easy"] == 1


# ── timed public responses (T2.7.1) ─────────────────────────────────────────

def submitted(client, db, monkeypatch, started):
    monkeypatch.setattr(subs_repo, "count_finalized_attempts", lambda db, **kw: 0)
    ann = Customer(id=5, organisation_id=10, first_name="Ann", last_name="Lee", email="ann@acme.io")
    monkeypatch.setattr(customers_repo, "get_by_email", lambda db, **kw: ann)
    res = client.post("/public/forms/tok/submit", json={
        "customer": {"email": "ann@acme.io", "first_name": "Ann", "last_name": "Lee"},
        "answers": {"1": 9}, "started": started,
    })
    assert res.status_code == 201, res.text
    return [o for o in db.added if isinstance(o, Submission)][-1]


def test_a_public_response_is_timed_from_opening_the_form(client, db, form, monkeypatch):
    token = client.get("/public/forms/tok").json()["started"]
    real = behaviour._now
    with monkeypatch.context() as m:
        m.setattr("modules.public_api.service._now", lambda: real() + timedelta(seconds=90))
        sub = submitted(client, db, m, token)
    assert 88 <= results_service.duration_of(sub) <= 91


@pytest.mark.parametrize("token", [
    None, "forged.token",
    lambda: behaviour.started_token(8),  # another form's
    lambda: behaviour.attempt_token(7, 1),  # another kind of token
])
def test_without_a_usable_time_a_response_is_not_timed(client, db, form, monkeypatch, token):
    sub = submitted(client, db, monkeypatch, token() if callable(token) else token)
    assert sub.started_at == sub.submitted_at and results_service.duration_of(sub) is None


def test_a_page_left_open_for_days_or_from_the_future_is_not_timed(form):
    token = behaviour.started_token(7)
    now = datetime.now(timezone.utc)
    late, early = now + timedelta(days=2), now - timedelta(hours=1)
    assert behaviour.started_from(7, token, late) == late
    assert behaviour.started_from(7, token, early) == early


# ── export (T2.7.5) ─────────────────────────────────────────────────────────

GRID = {"rows": ["Speed", "Staff"], "columns": ["Bad", "Good"]}


@pytest.fixture
def exported(monkeypatch, form):
    form.settings = {"hidden_fields": [{"key": "campaign", "label": "Campaign"}]}
    form.fields = [
        question(1, "rating"), question(2, "text", question="=cmd|' /C calc'!A0"), question(3, "choice_grid", config=GRID),
        question(4, "multi_choice", options=["A", "B"]), question(5, "boolean"), question(6, "heading"),
    ]
    form.current_version = None
    form.test_versions[:] = [republish(form)]
    subs = [make_submission(
        form, id=1, status="submitted", user_id=None, customer_id=5, started_at=START,
        submitted_at=START + timedelta(seconds=30), score=0.0, scores={"total": 0, "scored": False},
        contact={"email": "ann@acme.io", "first_name": "Ann", "last_name": "أحمد", "phone": "+2010"},
        hidden_fields={"campaign": "@summer"},
        answers={"1": 4, "2": "=HYPERLINK(\"http://evil\")\x00", "3": {"Speed": "Good"}, "4": ["A", "B"], "5": True},
    )]
    subs[0].subject_employee = Employee(id=3, first_name="Sara", last_name="Ali", organisation_id=10)
    subs[0].subject_unit = Unit(id=31, name="Cairo", organisation_id=10)
    calls = []

    def after(db, *, after_id, **kw):
        calls.append(kw)
        return [s for s in subs if s.id > after_id]

    monkeypatch.setattr(results_repo, "count_submissions", lambda db, **kw: len(subs))
    monkeypatch.setattr(results_repo, "submissions_after", after)
    form.subs, form.calls = subs, calls
    return form


def rows_of(res):
    return list(csv.reader(io.StringIO(res.content.decode("utf-8-sig"))))


def test_csv_has_a_row_per_response_and_a_column_per_question(client, exported):
    res = post(client, ADMIN, "export", format="csv")
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("text/csv") and res.headers["cache-control"] == "no-store"
    assert res.content.startswith("﻿".encode())
    header, row = rows_of(res)
    cells = dict(zip(header, row))
    assert cells["Respondent"] == "Ann أحمد" and cells["Email"] == "ann@acme.io"
    assert cells["About employee"] == "Sara Ali" and cells["About branch"] == "Cairo"
    assert cells["Time taken (seconds)"] == "30" and cells["Submitted (UTC)"] == "2026-03-01 09:00:30"
    # an unscored questionnaire has no score, not 0
    assert cells["Score"] == ""
    assert cells["rating 1"] == "4" and cells["multi_choice 4"] == "A; B" and cells["boolean 5"] == "Yes"
    assert cells["choice_grid 3 [Speed]"] == "Good" and cells["choice_grid 3 [Staff]"] == ""
    assert "heading 6" not in cells


def test_csv_never_leaves_a_formula(client, exported):
    header, row = rows_of(post(client, ADMIN, "export", format="csv"))
    for cell in header + row:
        assert not cell.startswith(("=", "+", "-", "@"))
    assert row[header.index("Campaign")] == "'@summer" and row[header.index("Phone")] == "'+2010"


def test_excel_writes_text_as_text_and_numbers_as_numbers(client, exported):
    res = post(client, ADMIN, "export", format="xlsx")
    sheet = load_workbook(io.BytesIO(res.content)).active
    header = [c.value for c in sheet[1]]
    row = dict(zip(header, sheet[2]))
    assert row["rating 1"].value == 4 and row["rating 1"].data_type == "n"
    answer = row["=cmd|' /C calc'!A0"]
    assert answer.value == '=HYPERLINK("http://evil")' and answer.data_type == "s"
    assert sheet.cell(1, header.index("=cmd|' /C calc'!A0") + 1).data_type == "s"


def test_the_headers_are_in_the_callers_language(client, exported):
    res = client.post("/results/export", headers={**ADMIN, "Accept-Language": "ar"}, json={"form_id": 7, "format": "csv"})
    header, row = rows_of(res)
    assert header[0] == "الرد" and "نعم" in row


def test_answers_to_older_versions_land_in_the_same_columns(client, exported, monkeypatch):
    old = exported.current_version
    # restored with a new id: the key is what ties the answers together
    exported.fields[0] = question(99, "rating", key="k1", question="Rating now", order=1)
    exported.fields = exported.fields[:1] + [question(7, "text", question="New")]
    new = republish(exported)
    exported.test_versions[:] = [new, old]
    header, row = rows_of(post(client, ADMIN, "export", format="csv"))
    cells = dict(zip(header, row))
    assert cells["Rating now"] == "4" and cells["New"] == "" and cells["boolean 5"] == "Yes"


def test_an_anonymous_response_names_nobody(client, exported):
    s = exported.subs[0]
    s.customer_id, s.contact, s.respondent_key = None, None, "k" * 64
    header, row = rows_of(post(client, ADMIN, "export", format="csv"))
    cells = dict(zip(header, row))
    assert cells["Respondent"] == "Anonymous" and cells["Email"] == "" and cells["Phone"] == ""


def test_the_export_is_scoped_filtered_and_audited(client, db, exported):
    post(client, REVIEWER, "export", format="csv", filters={"min_score": 5})
    call = exported.calls[0]
    assert call["organisation_id"] == 10 and call["form_id"] == 7
    where = sql(call["conditions"])
    assert "IN (31, 32)" in where and "status IN ('submitted', 'late')" in where and "score >= 5" in where
    [event] = [o for o in db.added if isinstance(o, AuditEvent)]
    assert event.action == "form.results_exported" and event.organisation_id == 10 and event.entity_id == 7
    assert event.data == {"format": "csv", "responses": 1, "filters": ["min_score"]}


def test_a_reviewer_without_units_exports_only_the_header(client, exported):
    res = post(client, employee_token(id=5, permissions=["submissions:read"]), "export", format="csv")
    assert res.status_code == 200 and len(rows_of(res)) == 1 and exported.calls == []


def test_too_many_responses_are_refused_before_reading_them(client, exported, monkeypatch):
    monkeypatch.setattr(results_repo, "count_submissions", lambda db, **kw: 20001)
    res = post(client, ADMIN, "export")
    assert res.status_code == 422 and res.json()["error"] == "results.export_too_many" and exported.calls == []


def test_exports_are_rate_limited(client, exported):
    codes = [post(client, ADMIN, "export", format="csv").status_code for _ in range(11)]
    assert codes[:10] == [200] * 10 and codes[10] == 429


# ── the submissions list and one response (T2.7.6, T2.7.7) ──────────────────

@pytest.fixture
def listed(monkeypatch):
    calls = []

    def items(db, **kw):
        calls.append(kw)
        return []

    monkeypatch.setattr(subs_repo, "list_submissions", items)
    monkeypatch.setattr(subs_repo, "count_submissions", lambda db, **kw: 0)
    return calls


def test_the_list_takes_the_results_filters(client, form, listed, monkeypatch):
    monkeypatch.setattr(units_repo, "descendants_in_organisation", lambda db, roots, org: {30, 31} if org == 10 else set())
    res = client.get("/submissions?form_id=7&unit_id=30&subject_employee_id=3&min_score=40&max_score=90"
                     "&submitted_from=2026-01-01T00:00:00Z&sort_by=score", headers=ADMIN)
    assert res.status_code == 200, res.text
    where = sql(listed[0]["conditions"])
    assert "IN (30, 31)" in where and "subject_employee_id IN (3)" in where
    assert "score >= 40" in where and "score <= 90" in where and "2026-01-01" in where
    assert listed[0]["organisation_id"] == 10 and listed[0]["sort_by"] == "score"


def test_people_cannot_find_their_unrevealed_score_by_filtering_or_sorting(client, form, listed):
    res = client.get("/submissions?form_id=7&min_score=50&sort_by=score", headers=NOBODY)
    assert res.status_code == 200
    assert listed[0]["user_id"] == 6 and listed[0]["sort_by"] == "started_at"
    assert "score" not in sql(listed[0]["conditions"])


def test_bad_list_filters_are_refused(client, form, listed):
    assert client.get("/submissions?min_score=90&max_score=10", headers=ADMIN).status_code == 422
    assert client.get("/submissions?min_score=abc", headers=ADMIN).status_code == 422
    assert listed == []


def test_pages_never_repeat_or_lose_a_row():
    class Session:
        def execute(self, stmt):
            self.sql = str(stmt.compile(dialect=postgresql.dialect()))
            return self

        def scalars(self):
            return self

        def all(self):
            return []

    for direction in ("asc", "desc"):
        session = Session()
        subs_repo.list_submissions(session, organisation_id=10, sort_by="score", sort_dir=direction)
        assert f"ORDER BY submissions.score {direction.upper()} NULLS LAST, submissions.id {direction.upper()}" in session.sql


def test_one_response_says_who_where_and_how_long(client, form, monkeypatch):
    sub = make_submission(
        form, status="submitted", user_id=None, customer_id=5, started_at=START, submitted_at=START + timedelta(seconds=75),
        score=0.0, scores={"total": 0, "scored": False}, answers={"1": 9},
        contact={"email": "ann@acme.io", "first_name": "Ann", "last_name": "Lee", "phone": None},
    )
    sub.subject_employee = Employee(id=3, first_name="Sara", last_name="Ali", organisation_id=10)
    sub.subject_unit = Unit(id=31, name="Cairo", organisation_id=10)
    monkeypatch.setattr(subs_repo, "get_submission", lambda db, sid: sub if sid == 500 else None)
    monkeypatch.setattr(forms_service, "media_for", lambda db, form, **kw: {})
    body = client.get("/submissions/500/detail", headers=ADMIN).json()
    assert body["form_name"] == "Safety exam" and body["can_review"] is True
    assert body["subject_employee_name"] == "Sara Ali" and body["subject_unit_name"] == "Cairo"
    assert body["duration_seconds"] == 75 and body["scored"] is False
    assert body["contact"]["email"] == "ann@acme.io"
    assert client.get("/submissions/500/detail", headers=OTHER_ORG).status_code == 404
