"""E3.8: a query as SQL. Nothing here connects to Postgres: the statement is
compiled for it and its text and parameters are read. The filters are also run,
on SQLite, against the shared rule engine."""

import re
import sqlite3

import pytest
from pydantic import ValidationError
from sqlalchemy import column, create_engine, event, select, table
from sqlalchemy.dialects import postgresql
from sqlalchemy.pool import StaticPool

from common.errors import AppError
from common.services import rules
from modules.dashboards import repository
from modules.dashboards.compiler import Scope, _Compiler, compile_query, shown_unit
from modules.dashboards.sources import SHARED, SourceField, fields_of, merge_offered
from modules.forms.model import FormField
from modules.schemas.dto import Query
from modules.submissions.model import Submission
from tests.conftest import make_form, republish

PG = postgresql.dialect()
ORG, FORM = 9010, 9007
FIELDS = {f.name: f for f in (
    *SHARED,
    SourceField("answers.one", "choice", key="one", question_type="single_choice", offered=frozenset({"Good", "Bad"})),
    SourceField("answers.many", "choice", key="many", question_type="multi_choice", multiple=True,
                offered=frozenset({"Price", "Staff"})),
    SourceField("answers.city", "choice", key="city", question_type="lookup"),
    SourceField("answers.yes", "boolean", key="yes", question_type="boolean"),
    SourceField("answers.scale", "number", key="scale", question_type="scale", measure=True),
    SourceField("answers.price", "number", key="price", question_type="currency", dimension=False, measure=True),
    SourceField("answers.day", "date", key="day", question_type="date"),
)}
COUNT = [{"name": "n", "agg": "count"}]


def query(**parts) -> Query:
    return Query.model_validate({"source": {"type": "form", "form_id": FORM}, "measures": COUNT, **parts})


def compiled(q=None, *, units=None, policy="all", filters=(), organisation_id=ORG, **parts):
    statement = compile_query(
        q or query(**parts), FIELDS,
        Scope(organisation_id, FORM, unit_ids=units, attempt_policy=policy, timezone="Africa/Cairo"), filters=filters,
    ).compile(dialect=PG)
    return " ".join(str(statement).split()), statement.params


def by(*names, **more):
    return [{"field": name, **more} for name in names]


def refused(code, path, **parts):
    with pytest.raises(AppError) as error:
        compiled(**parts)
    assert (error.value.status_code, error.value.code, error.value.params) == (422, f"dashboards.{code}", {"path": path})


# --- the organisation and the units ------------------------------------------------


def scopes_of(sql: str) -> dict[str, int]:
    """Each real table read, by the name it has there -> how often it is read."""
    found = {}
    for name, alias in re.findall(
        r"(?:FROM|JOIN) (submissions|submission_values|employees|units|forms|customers)\b(?: AS (\w+))?", sql
    ):
        found[alias or name] = found.get(alias or name, 0) + 1
    return found


@pytest.mark.parametrize("policy", ["all", "best", "latest", "average"])
@pytest.mark.parametrize("units", [None, [31, 32]])
def test_every_table_read_names_the_organisation(policy, units):
    sql, params = compiled(query(
        dimensions=by("answers.many", "branch", "unit", "employee", "answers.day"),
        measures=[*COUNT, {"name": "s", "agg": "avg", "field": "score"},
                  {"name": "p", "agg": "sum", "field": "answers.price"}],
        filters={"==": [{"var": "answers.yes"}, True]},
    ), units=units, policy=policy)
    tables = scopes_of(sql)
    assert {"submissions", "submission_values", "branch"} <= set(tables)
    assert sum(1 for name in tables if name.startswith("employees")) == (2 if units else 1)
    for name, times in tables.items():
        conditions = re.findall(rf"\b{name}\.organisation_id = %\((\w+)\)s", sql)
        assert len(conditions) >= times, name
        assert {params[p] for p in conditions} == {ORG}
    # and, where it has one, the form
    for name in tables:
        if name.startswith(("submission", "a")):
            assert {params[p] for p in re.findall(rf"\b{name}\.form_id = %\((\w+)\)s", sql)} == {FORM}


def test_a_statement_from_the_cache_takes_the_new_caller_s_scope():
    """SQLAlchemy compiles a statement once and swaps the values in: the
    organisation has to be one of them wherever it is written."""
    for policy in ("all", "best", "average"):
        mine, theirs = (
            compile_query(
                query(dimensions=by("answers.many", "branch")), FIELDS,
                Scope(org, form, unit_ids=units, attempt_policy=policy, timezone="UTC"),
            )
            for org, form, units in ((9010, 9007, [31, 32]), (8020, 8008, [41]))
        )
        key, other = mine._generate_cache_key(), theirs._generate_cache_key()
        assert key == other
        params = mine.compile(dialect=PG, cache_key=key).construct_params(extracted_parameters=other.bindparams)
        values = list(params.values())
        assert 8020 in values and 8008 in values and [41] in values
        assert not [v for v in values if v in (9010, 9007) or v == [31, 32]]


def test_the_caller_s_units_limit_the_counted_unit():
    sql, params = compiled(units=[31, 32])
    assert [v for v in params.values() if v == [31, 32]] == [[31, 32]]
    assert "coalesce(submissions.subject_unit_id, (SELECT submission_values.unit_id" in sql.split("WHERE submissions.organisation_id")[1]
    # none given (admins, the form's creator): no such condition
    sql, params = compiled()
    assert "subject_unit_id" not in sql.split("WHERE submissions.organisation_id")[1]


def test_only_finished_responses_count_and_attempts_as_results_does():
    sql, params = compiled()
    assert "submissions.status IN" in sql and ["submitted", "late"] in params.values()
    assert "row_number()" not in sql
    assert "ORDER BY submissions.score DESC" in compiled(policy="best")[0]
    assert "ORDER BY coalesce(submissions.submitted_at, submissions.started_at) DESC" in compiled(policy="latest")[0]


def test_an_average_score_is_per_person_when_the_form_averages_attempts():
    score = query(dimensions=by("status"), measures=[{"name": "s", "agg": "avg", "field": "score"}])
    sql, _ = compiled(score, policy="average")
    assert "count(x.m0) OVER (PARTITION BY x.person, x.d0) AS attempts" in sql
    assert "OVER" not in compiled(score)[0] and "avg(x.m0) AS m0" in compiled(score)[0]
    # other measures count every attempt
    assert "OVER" not in compiled(query(measures=[{"name": "s", "agg": "max", "field": "score"}]), policy="average")[0]


# --- the shape of the statement ----------------------------------------------------


def test_a_query_groups_labelled_columns_and_asks_for_one_row_more():
    sql, params = compiled(query(
        dimensions=[{"field": "submitted_at", "bucket": "week"}, {"field": "answers.one"}],
        measures=[{"name": "responses", "agg": "count"}, {"name": "average", "agg": "avg", "field": "answers.scale"}],
        sort=[{"by": "average", "direction": "desc"}], limit=25,
    ))
    assert sql.startswith("SELECT x.d0 AS d0, x.d1 AS d1, count(*) AS m0, avg(x.m1) AS m1 FROM (SELECT ")
    assert "GROUP BY x.d0, x.d1 ORDER BY m1 DESC NULLS LAST, d0 ASC NULLS LAST, d1 ASC NULLS LAST LIMIT" in sql
    assert params[re.search(r"LIMIT %\((\w+)\)s$", sql)[1]] == 26
    # the names the request gave are only keys of the answer
    assert "responses" not in sql and "average" not in sql


def test_a_number_alone_has_no_groups():
    sql, _ = compiled()
    assert "GROUP BY" not in sql and "ORDER BY" not in sql and sql.startswith("SELECT count(*) AS m0 FROM")


@pytest.mark.parametrize("bucket", ["week", "month", "quarter", "year"])
def test_a_date_is_grouped_by_periods_of_the_organisation_s_days(bucket):
    sql, params = compiled(query(dimensions=by("submitted_at", bucket=bucket)))
    day = r"CAST\(timezone\(%\((\w+)\)s, r\.submitted_at\) AS DATE\)"
    found = re.search(rf"CAST\(date_trunc\(%\((\w+)\)s, CAST\({day} AS TIMESTAMP WITHOUT TIME ZONE\)\) AS DATE\) AS d0", sql)
    assert (params[found[1]], params[found[2]]) == (bucket, "Africa/Cairo")
    for plain in (by("submitted_at"), by("submitted_at", bucket="day")):
        assert "date_trunc" not in compiled(query(dimensions=plain))[0]


def test_a_response_counts_once_under_each_option_picked():
    sql, _ = compiled(query(dimensions=by("answers.many")))
    assert "LEFT OUTER JOIN LATERAL (SELECT DISTINCT CASE WHEN" in sql and "jsonb_array_elements_text" in sql


def test_counting_a_question_counts_who_answered_it():
    sql, _ = compiled(query(measures=[{"name": "n", "agg": "count", "field": "answers.many"}]))
    assert re.search(r"count\(x\.m0\) AS m0 .*CASE WHEN \((a\d+)\.id IS NOT NULL\) THEN %\(\w+\)s END AS m0", sql)


def test_numbers_past_the_limit_are_no_numbers():
    sql, params = compiled(query(measures=[{"name": "n", "agg": "sum", "field": "answers.price"}]))
    found = re.search(r"CASE WHEN \(abs\((a\d+)\.value_number\) <= %\((\w+)\)s\) THEN \1\.value_number END AS m0", sql)
    assert params[found[2]] == 1e15


# --- what somebody typed -----------------------------------------------------------


@pytest.mark.parametrize("name", ["answers.one", "answers.many"])
def test_a_typed_answer_is_only_ever_other(name):
    sql, params = compiled(query(
        dimensions=by(name), filters={"any_of": [{"var": name}, ["my secret complaint"]]},
    ))
    text = r"(?:a\d+\.value_text|i\d+\.value)"
    # read only through the CASE that keeps the options offered
    guarded = rf"CASE WHEN \({text} IS NULL\) THEN NULL WHEN \({text} IN \(__\[POSTCOMPILE_\w+\]\)\) THEN {text} ELSE %\((\w+)\)s END"
    others = re.findall(guarded, sql)
    assert len(others) == 2 and {params[p] for p in others} == {"__other__"}
    left = re.sub(guarded, "", sql)
    left = re.sub(r"WHEN \(a\d+\.value_text IS NOT NULL\) THEN jsonb_build_array\(a\d+\.value_text\)", "", left)
    assert not re.search(text, left)
    assert sorted(FIELDS[name].offered) in params.values()


def test_what_versions_offered_is_joined_with_or_without_spaces():
    offered = merge_offered([
        ("q", ["Good ", "Bad"], None), ("q", ["Fine"], {"multiple": True}), ("w", None, {"multiple": False}),
    ])
    assert offered["q"].options == {"Good ", "Good", "Bad", "Fine"} and offered["q"].several
    assert offered["w"].options == frozenset() and not offered["w"].several


# --- the fields of a form ----------------------------------------------------------

EVERY_TYPE = [
    "single_choice", "multi_choice", "dropdown", "image_choice", "boolean", "lookup", "date", "scale", "nps", "rating",
    "number", "currency", "slider",
    "text", "long_text", "email", "phone_number", "file", "time", "likert", "choice_grid", "checkbox_grid", "ranking",
    "heading", "paragraph", "image", "video",
]
OFFERED_TYPES = EVERY_TYPE[:13]


def form_with(types, **config):
    form = make_form(published=False, type="questionnaire", sections=None)
    form.fields = [
        FormField(id=200 + i, key=f"k{i}", question=f"Ask {t}", type=t, order=i, is_required=False, score_weight=0,
                  options=["A", "B"] if "choice" in t or t in ("dropdown", "ranking") else None, config=config.get(t))
        for i, t in enumerate(types)
    ]
    republish(form)
    return form


def test_only_the_question_types_named_are_offered():
    fields = fields_of(form_with(EVERY_TYPE), {})
    questions = {f.question_type: f for f in fields.values() if f.key}
    assert list(questions) == OFFERED_TYPES
    assert {t for t, f in questions.items() if f.measure} == {"scale", "nps", "rating", "number", "currency", "slider"}
    assert {t for t, f in questions.items() if not f.dimension} == {"number", "currency", "slider"}
    assert [t for t, f in questions.items() if f.multiple] == ["multi_choice"]
    assert [f.name for f in fields.values() if not f.key] == [
        "submitted_at", "unit", "branch", "employee", "status", "score", "decision_hours",
    ]
    assert questions["scale"].options == [{"value": i, "label": str(i)} for i in range(1, 6)]


def test_a_question_s_config_decides_the_rest():
    fields = fields_of(form_with(
        ["single_choice", "image_choice", "date"],
        single_choice={"allow_other": True}, date={"include_year": False},
    ), {"k1": merge_offered([("k1", ["A"], {"multiple": True})])["k1"]}, "ar")
    assert fields["answers.k0"].options[-1] == {"value": "__other__", "label": "إجابات أخرى"}
    # it took several pictures in an earlier version
    assert fields["answers.k1"].multiple and "answers.k2" not in fields


def test_options_are_written_as_their_answers_are_stored():
    form = form_with(["single_choice", "multi_choice", "image_choice", "image_choice"])
    for f in form.fields:
        f.options = [" A ", "B"]
    republish(form)
    fields = fields_of(form, merge_offered([("k3", [" A "], {"multiple": True})]))
    values = [[o["value"] for o in fields[f"answers.k{i}"].options] for i in range(4)]
    assert values == [[" A ", "B"], ["A", "B"], [" A ", "B"], ["A", "B"]]


# --- refusals ----------------------------------------------------------------------


@pytest.mark.parametrize("name", ["answers.text", "answers.nope", "email", "submissions.answers", "answers", "id"])
def test_a_field_the_source_lacks_is_refused_everywhere(name):
    refused("unknown_field", "query.dimensions[0]", dimensions=by(name))
    refused("unknown_field", "query.measures[0]", measures=[{"name": "n", "agg": "count", "field": name}])
    with pytest.raises(AppError) as error:
        compiled(query(filters={"not": [{"empty": [{"var": name}]}]}))
    assert (error.value.code, error.value.params) == (
        "dashboards.unknown_field", {"path": "query.filters.not[0].empty[0]"})
    # nothing the request wrote is in the message
    assert name not in str(error.value.detail).replace("query.filters", "")


def test_fields_are_used_for_what_they_are():
    refused("not_a_dimension", "query.dimensions[1]", dimensions=by("unit", "score"))
    refused("not_a_dimension", "query.dimensions[0]", dimensions=by("answers.price"))
    refused("bucket_not_date", "query.dimensions[0]", dimensions=by("unit", bucket="week"))
    refused("not_a_measure", "query.measures[0]", measures=[{"name": "n", "agg": "avg", "field": "answers.one"}])
    refused("duplicate_column", "query", dimensions=by("unit", "unit"))
    refused("duplicate_column", "query", dimensions=by("unit"), measures=[{"name": "unit", "agg": "count"}])


V = {"var": "answers.one"}


@pytest.mark.parametrize("rule, path", [
    (True, ""), ([V], ""), (V, ""), ({"lower": V}, ""), ({"if": [True, True]}, ""),
    ({"and": [{"empty": V}, True]}, ".and[1]"),
    ({"==": [V, V]}, ""), ({"==": [1, 1]}, ""),
    ({"==": [{"var": ["answers.one", "x"]}, "Good"]}, ".==[0]"),
    ({"==": [{"lower": V}, "good"]}, ".==[0]"),
    ({"==": [{"var": {"lower": "UNIT"}}, 1]}, ".==[0]"),
    ({"==": [V, 1]}, ".==[1]"), ({"==": [V, ["Good"]]}, ".==[1]"),
    ({"==": [{"var": "answers.many"}, "Price"]}, ""),
    ({"in": ["Price", {"var": "answers.many"}]}, ".in[0]"), ({"in": [{"var": "answers.many"}, ["Price"]]}, ".in[1]"),
    ({"in": [V, "Good"]}, ".in[1]"), ({"any_of": [V, ["Good", {"lower": "X"}]]}, ".any_of[1][1]"),
    ({"all_of": [{"var": "answers.many"}, ["Price"]]}, ""),
    ({"<": [1, {"var": "answers.scale"}, 5]}, ""), ({">": [{"var": "answers.yes"}, True]}, ""),
    ({">": [{"var": "answers.scale"}, "3"]}, ".>[1]"), ({">": [{"var": "answers.scale"}, None]}, ".>[1]"),
    ({">": [{"var": "answers.scale"}, 10**400]}, ".>[1]"), ({"==": [{"var": "unit"}, 1.5]}, ".==[1]"),
    ({"==": [{"var": "unit"}, 2**63]}, ".==[1]"), ({"==": [{"var": "unit"}, True]}, ".==[1]"),
    ({"==": [{"var": "submitted_at"}, "yesterday"]}, ".==[1]"),
    ({"==": [{"var": "submitted_at"}, "2026-02-30"]}, ".==[1]"),
])
def test_any_other_rule_is_refused_with_its_place(rule, path):
    with pytest.raises(AppError) as error:
        compiled(query(filters=rule))
    assert (error.value.code, error.value.params) == (
        "dashboards.filter_unsupported", {"path": f"query.filters{path}"})


# --- injection ---------------------------------------------------------------------

EVIL = "x'); DROP TABLE forms; --"


@pytest.mark.parametrize("parts", [
    {"dimensions": [{"field": EVIL}]},
    {"dimensions": [{"field": "unit", "bucket": EVIL}]},
    {"measures": [{"name": EVIL, "agg": "count"}]},
    {"measures": [{"name": "n", "agg": EVIL}]},
    {"measures": [{"name": "n", "agg": "count", "field": EVIL}]},
    {"sort": [{"by": EVIL}]},
    {"sort": [{"by": "n", "direction": EVIL}]},
    {"limit": EVIL},
    {"source": {"type": EVIL, "form_id": 1}},
    {"source": {"type": "form", "form_id": EVIL}},
    {"filters": {EVIL: [1]}},
    {"extra": EVIL},
])
def test_names_that_aren_t_names_are_refused(parts):
    with pytest.raises(ValidationError):
        query(**parts)


def test_every_value_of_a_request_is_a_parameter():
    offered = SourceField("answers.one", "choice", key=EVIL, question_type="single_choice", offered=frozenset({EVIL}))
    fields = {**FIELDS, "answers.one": offered}
    var = {"var": "answers.one"}
    q = query(
        dimensions=[{"field": "answers.one", "label": EVIL}], measures=[{"name": "n", "agg": "count", "label": EVIL}],
        filters={"and": [
            {"==": [var, EVIL]}, {"!=": [var, EVIL]}, {"<": [var, EVIL]}, {">=": [EVIL, var]}, {"in": [var, [EVIL, None]]},
            {"any_of": [{"var": "answers.many"}, [EVIL]]}, {"==": [{"var": "status"}, EVIL]},
            {"==": [{"var": "answers.city"}, EVIL]},
        ]},
    )
    statement = compile_query(
        q, fields, Scope(ORG, FORM, timezone=EVIL), filters=[(offered, [EVIL])],
    ).compile(dialect=PG)
    assert "DROP" not in str(statement) and "'" not in re.sub(r"'\[\]'::jsonb", "", str(statement))
    held = [v for v in statement.params.values() if EVIL in (v if isinstance(v, list) else [v])]
    assert len(held) >= 12
    with pytest.raises(AppError):  # as a field a rule names, it is no field
        compiled(query(filters={"==": [{"var": EVIL}, 1]}))


# --- filters mean what the rule engine says ----------------------------------------

RESPONSES = table("r", *(column(c) for c in (
    "id", "unit_id", "submitted_at", "status", "employee_id", "score", "person")))
# (id, unit, status, score) and the answers: one, city, yes, scale
WORLD = [
    (1, 31, "submitted", 80.0, {"one": "Good", "city": "EG", "yes": True, "scale": 5}),
    (2, None, "late", None, {"one": "typed by hand", "yes": False, "scale": "na"}),
    (3, 32, "submitted", 0.0, {}),
    (4, 31, "late", 55.5, {"one": "Bad", "scale": 0}),
    # retention took the typed text out and kept the row
    (5, 31, "late", None, {"one": None}),
]


@pytest.fixture(scope="module")
def sqlite():
    engine = create_engine("sqlite://", poolclass=StaticPool)

    @event.listens_for(engine, "connect")
    def _collation(connection, _):
        if isinstance(connection, sqlite3.Connection):
            connection.create_collation("C", lambda a, b: (a > b) - (a < b))

    with engine.begin() as c:
        c.exec_driver_sql("CREATE TABLE r (id, unit_id, submitted_at, status, employee_id, score, person)")
        c.exec_driver_sql(
            "CREATE TABLE submission_values (id INTEGER PRIMARY KEY, submission_id, organisation_id, form_id, "
            "question_key, question_type, value_text, value_number, value_bool, value_date, value_json)")
        for id_, unit, status, score, answers in WORLD:
            c.exec_driver_sql("INSERT INTO r (id, unit_id, status, score) VALUES (?, ?, ?, ?)", (id_, unit, status, score))
            for key, v in answers.items():
                name = "value_bool" if isinstance(v, bool) else "value_number" if isinstance(v, int) else "value_text"
                c.exec_driver_sql(
                    "INSERT INTO submission_values (submission_id, organisation_id, form_id, question_key, "
                    f"question_type, {name}) VALUES (?, ?, ?, ?, ?, ?)",
                    (id_, ORG, FORM, key, FIELDS[f"answers.{key}"].question_type, v))
        # rows under another organisation, form or type of question are never read
        for org, form, type_ in ((ORG + 1, FORM, "single_choice"), (ORG, FORM + 1, "single_choice"), (ORG, FORM, "text")):
            c.exec_driver_sql(
                "INSERT INTO submission_values (submission_id, organisation_id, form_id, question_key, question_type, "
                "value_text) VALUES (3, ?, ?, 'one', ?, 'Good')", (org, form, type_))
    return engine


def seen(answers: dict) -> dict:
    """As a rule sees them (forms.logic.answer_value)."""
    known = FIELDS["answers.one"].offered
    return {k: "__other__" if k == "one" and v not in known else v for k, v in answers.items() if v is not None}


def var(name):
    return {"var": name}


SAME = [
    {op: [var("answers.one"), value]} for op in ("==", "!=", "<", "<=", ">", ">=") for value in ("Good", "Bad", "zz")
] + [
    {op: [value, var("answers.scale")]} for op in ("==", "!=", "<", "<=", ">", ">=") for value in (0, 5, 3.5)
] + [
    {op: [var(name), None]} for op in ("==", "!=") for name in ("answers.one", "answers.scale", "answers.yes", "unit", "score")
] + [
    {op: [var("answers.yes"), value]} for op in ("==", "!=") for value in (True, False)
] + [
    {"in": [var("answers.one"), ["Good", "__other__"]]}, {"in": [var("answers.one"), ["Good", None]]},
    {"in": [var("answers.one"), []]}, {"in": [var("unit"), [31, 99]]}, {"in": [var("answers.scale"), [0, 5]]},
    {"any_of": [var("answers.one"), ["Good", None]]}, {"any_of": [var("answers.scale"), [5]]},
    {"any_of": [var("answers.one"), []]}, {"==": [var("answers.one"), "typed by hand"]},
    {"empty": var("answers.one")}, {"empty": [var("answers.scale")]}, {"empty": var("score")}, {"empty": var("status")},
    {"==": [var("status"), "late"]}, {">": [var("score"), 0]}, {"==": [var("answers.city"), "EG"]},
]
SAME += [{"not": rule} for rule in SAME] + [
    {"and": [{"not": {">": [var("answers.scale"), 3]}}, {"!=": [var("answers.one"), "Bad"]}]},
    {"or": [{"empty": var("unit")}, {"and": [{"==": [var("status"), "late"]}, {"<": [var("score"), 60]}]}]},
]


@pytest.mark.parametrize("rule", SAME, ids=str)
def test_a_filter_keeps_the_responses_the_rule_engine_would(sqlite, rule):
    c = _Compiler(FIELDS, Scope(ORG, FORM), RESPONSES)
    condition = c.condition(rule, "f")
    with sqlite.connect() as connection:
        rows = connection.execute(
            select(RESPONSES.c.id, condition.label("holds")).select_from(c.joins.clause).order_by(RESPONSES.c.id)
        ).all()
    expected = [
        rules.evaluate(rule, {"unit": unit, "status": status, "score": score, "answers": seen(answers)})
        for _, unit, status, score, answers in WORLD
    ]
    assert [row.id for row in rows] == [1, 2, 3, 4, 5]
    # true or false, never null
    assert [row.holds for row in rows] == [int(e) for e in expected]


# --- what may not be told ----------------------------------------------------------


@pytest.mark.parametrize("name", [n for n in FIELDS if n.startswith("answers.")])
def test_an_answer_is_read_only_as_the_type_of_its_question(name):
    """A key a written question had before can come back on a picker."""
    sql, params = compiled(query(measures=[{"name": "n", "agg": "count", "field": name}]))
    types = re.findall(r"\ba\d+\.question_type = %\((\w+)\)s", sql)
    assert [params[p] for p in types] == [FIELDS[name].question_type]


def test_the_sender_s_own_unit_is_hidden_when_they_may_not_be_told():
    """(user, customer, contact, key, subject unit, form, anonymised) and the unit shown.
    Every response counts under unit 31; form 2 is anonymous now."""
    engine = create_engine("sqlite://", poolclass=StaticPool)
    event.listen(engine, "connect", lambda connection, _: connection.create_function(
        "json_typeof", 1, lambda v: None if v is None else "null" if v == "null" else "object"))
    cases = [
        ((5, None, None, None, None, 1), 31), ((None, None, None, "key", None, 1), None),
        ((None, None, "null", "key", None, 1), None), ((None, None, None, "key", 40, 1), 40),
        ((None, 8, None, "key", None, 1), 31), ((None, None, '{"email": "a@b.co"}', "key", None, 1), 31),
        # retention went over it and took the key, and the form isn't anonymous
        ((None, None, "null", None, None, 1, "2026-12-01"), None), ((5, None, None, None, None, 1, "2026-12-01"), None),
        ((None, None, None, None, 40, 1, "2026-12-01"), 40),
        # the form was made anonymous after they answered
        ((5, None, None, None, None, 2), None), ((5, None, None, None, 40, 2), 40),
    ]
    with engine.begin() as c:
        c.exec_driver_sql(
            "CREATE TABLE submissions (id, user_id, customer_id, contact, respondent_key, subject_unit_id, form_id, "
            "anonymised_at)")
        c.exec_driver_sql("CREATE TABLE submission_values (submission_id, unit_id)")
        c.exec_driver_sql("CREATE TABLE employees (id, unit_id)")
        c.exec_driver_sql("CREATE TABLE forms (id, type, settings)")
        c.exec_driver_sql("INSERT INTO forms VALUES (1, 'questionnaire', ?), (2, 'questionnaire', ?)",
                          ("{}", '{"anonymous": true}'))
        for i, (row, _) in enumerate(cases):
            c.exec_driver_sql("INSERT INTO submissions VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (i, *row[:6], *(row[6:] or [None])))
            c.exec_driver_sql("INSERT INTO submission_values VALUES (?, 31)", (i,))
        shown = c.execute(select(Submission.id, shown_unit()).order_by(Submission.id)).all()
    assert [unit for _, unit in shown] == [unit for _, unit in cases]


def test_the_caller_s_limit_and_what_they_ask_for_test_different_units():
    """The oracle: a filter on the sender's unit would tell it, even with no
    column showing it."""
    q = query(dimensions=by("unit", "branch"), filters={"or": [
        {"==": [{"var": "unit"}, 31]}, {"not": {"in": [{"var": "branch"}, [32]]}}]})
    statement = compile_query(
        q, FIELDS, Scope(ORG, FORM, unit_ids=[31, 32]), filters=[(FIELDS["unit"], [33]), (FIELDS["branch"], [34])],
    ).compile(dialect=PG)
    sql, params = " ".join(str(statement).split()), statement.params
    inside, outside = sql.split(" AS r LEFT OUTER JOIN ")
    # the limit is on the counted unit, in the innermost layer
    limit = re.findall(r"submissions\.user_id AND employees_\d\.organisation_id = %\(\w+\)s\)\) IN "
                       r"\(__\[POSTCOMPILE_(\w+)\]\)", inside)
    assert [params[p] for p in limit] == [[31, 32]]
    # which hands on one unit only, the one that may be shown
    assert inside.count(" AS unit_id") == 1
    shown = inside.split(" AS unit_id")[0]
    assert "THEN submissions.subject_unit_id ELSE coalesce(submissions.subject_unit_id, (SELECT" in shown
    assert shown.endswith(" END")
    # and that is all the rest reads
    assert "submissions" not in outside and "employees" not in outside and "submission_values" not in outside
    assert "ON branch.id = r.unit_id" in outside
    asked = re.findall(r"coalesce\((?:r\.unit_id|branch\.id) IN \(__\[POSTCOMPILE_(\w+)\]\), false\)", outside)
    assert [params[p] for p in asked] == [[33], [34], [32]] and "coalesce(r.unit_id = %(" in outside


# --- running one -------------------------------------------------------------------


def test_the_timeout_is_for_the_chart_s_query_alone():
    ran = []

    class Db:
        def execute(self, statement):
            compiled = statement.compile(dialect=PG)
            ran.append((str(compiled), compiled.params))
            return self

        def mappings(self):
            return self

        def all(self):
            return [{"n": 1}]

    assert repository.run_chart(Db(), select(column("n")), timeout_ms=1234) == [{"n": 1}]
    before, chart, after = ran
    assert before[0].startswith("SELECT set_config(") and list(before[1].values()) == ["statement_timeout", "1234", True]
    assert chart[0] == "SELECT n" and after[0] == "SET LOCAL statement_timeout TO DEFAULT"


def test_what_was_offered_is_read_through_the_organisation_s_form():
    ran = []

    class Db:
        def execute(self, statement):
            ran.append(statement.compile(dialect=PG))
            return self

        def all(self):
            return []

    repository.offered_choices(Db(), FORM, ORG)
    sql, params = str(ran[0]), ran[0].params
    assert params[re.search(r"forms\.organisation_id = %\((\w+)\)s", sql)[1]] == ORG
    assert params[re.search(r"form_versions\.form_id = %\((\w+)\)s", sql)[1]] == FORM
