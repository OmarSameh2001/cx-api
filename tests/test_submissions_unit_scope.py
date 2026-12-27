"""A reader of one unit can't list another unit's submissions (T3.1.1, DP
T4.0.1, CL N07): the SQL GET /submissions really sends, for the page and for
its total. The other paths to a response are proved elsewhere: detail,
review, reveal, grading and files in test_ship_isolation.py, results and
export in test_results.py and test_e27_results.py. Real rows are checked by
cx-front/e2e/ship-isolation-curl.sh ("inside B: unit scoping of a reviewer")."""

import re
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from modules.units import repository as units_repo
from tests.conftest import employee_token

# the unit a response counts under: the branch it is about, else the one its
# answers have, else the respondent's own
COUNTED_UNIT = (
    "coalesce(submissions.subject_unit_id, "
    "(SELECT submission_values.unit_id FROM submission_values "
    "WHERE submission_values.submission_id = submissions.id LIMIT 1), "
    "(SELECT employees_1.unit_id FROM employees AS employees_1 WHERE employees_1.id = submissions.user_id))"
)
OWN_FORMS = "submissions.form_id IN (SELECT forms.id FROM forms WHERE forms.created_by = 4)"


def _reviewer(**kw):
    kw = {"unit_id": 1, "assigned_unit_ids": [1, 2], "permissions": ["submissions:read"], **kw}
    return employee_token(id=4, organisation_id=10, **kw)


@pytest.fixture
def where(client, db, monkeypatch):
    """GET /submissions with these headers -> the WHERE of the page's query
    and of the total's, as Postgres gets them."""

    def ask(headers, query=""):
        sent = []

        def execute(stmt, *args, **kw):
            sql = str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
            # the outermost WHERE, without the ORDER BY; aliases are numbered as they come
            text = re.sub(r"\bemployees_\d+\b", "employees_1", " ".join(sql.split()))
            sent.append(text.split(" WHERE ", 1)[1].split(" ORDER BY ")[0])
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=list), scalar_one=lambda: 0)

        monkeypatch.setattr(db, "execute", execute)
        res = client.get(f"/submissions{query}", headers=headers)
        assert res.status_code == 200, res.text
        page, total = sent
        return page, total

    return ask


def test_a_reviewer_lists_and_counts_only_their_units_and_their_own_forms(where):
    page, total = where(_reviewer())
    assert page == total == f"({OWN_FORMS} OR {COUNTED_UNIT} IN (1, 2)) AND forms.organisation_id = 10"


def test_asking_for_another_unit_or_a_form_only_narrows_the_list(where, monkeypatch):
    monkeypatch.setattr(units_repo, "descendants_in_organisation", lambda db, roots, org: set(roots))
    for sql in where(_reviewer(), "?unit_id=9&form_id=7"):
        # the unit asked for is the one that may be shown (E3.8)
        assert f"THEN submissions.subject_unit_id ELSE {COUNTED_UNIT} END IN (9) AND ({OWN_FORMS} OR {COUNTED_UNIT} IN (1, 2)) AND " in sql
        assert sql.endswith("submissions.form_id = 7 AND forms.organisation_id = 10")


def test_a_reviewer_without_a_unit_lists_only_their_own_forms(where):
    for sql in where(_reviewer(unit_id=None, assigned_unit_ids=[])):
        # an empty list of units matches nothing
        assert sql == f"({OWN_FORMS} OR {COUNTED_UNIT} IN (NULL) AND (1 != 1)) AND forms.organisation_id = 10"


def test_an_admin_lists_every_unit_of_their_organisation_only(where):
    page, total = where(_reviewer(is_admin=True))
    assert page == total == "forms.organisation_id = 10"
