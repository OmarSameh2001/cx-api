"""What the M3 milestone check found around running workflows (M3_FINDINGS.md):
which way a condition went, in the audit log (C2), and what publishing a form
breaks (E6)."""

from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import CompileError

from modules.audit import repository as audit_repo
from modules.auth.dto import EmployeePrincipal
from modules.dashboards import repository as dashboards_repo
from modules.forms import repository as forms_repo
from modules.submissions.service import reviewer_conditions
from modules.workflows import checks
from modules.workflows import repository as workflows_repo
from tests.conftest import employee_token, republish
from tests.test_dashboards_e38 import by, create, who, widget
from tests.test_dashboards_e38 import world as boards  # noqa: F401  (a fixture)
from tests.test_sender_leaks_e37 import desk, events, history  # noqa: F401  (desk is a fixture)
from tests.test_workflow_tasks_e35 import A, R, approval, decide, office, start, world  # noqa: F401  (fixtures)
from tests.workflow_world import ORG, OTHER, document, node, straight

# before the desk stands in for it
REAL_READABLE = audit_repo.readable_responses


class Rows:
    """A session that answers with these rows and keeps what was asked."""

    def __init__(self, rows=()):
        self.rows, self.asked = list(rows), []

    def execute(self, stmt):
        try:
            sql = stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        except CompileError:  # JSON can't be written out
            sql = stmt.compile(dialect=postgresql.dialect())
            sql = f"{sql} {sql.params}"
        self.asked.append(" ".join(str(sql).split()))
        return self

    scalars = execute

    def all(self):
        return self.rows

    def __iter__(self):
        return iter(self.rows)


def branching(step=None):
    return document(
        node("c", "condition", branches=[{"id": "long", "when": {">": [{"var": "fields.days"}, 3]}}]),
        step or approval(), node("ok", "end", outcome=A), node("no", "end", outcome=R),
        links=[("t", "next", "c"), ("c", "long", "ask"), ("c", "default", "ok"), ("ask", "approved", "ok"),
               ("ask", "rejected", "no")],
    )


# --- C2: which way a condition went --------------------------------------------------------


def test_the_log_says_which_way_it_went_only_to_who_reviews_the_response(desk):  # noqa: F811
    start(desk, branching())
    decide(desk, 3, 1)
    desk.later(minutes=1)
    desk.run()
    for readable in (set(), {500}):
        desk.readable = readable
        for page in (events(desk), history(desk), history(desk, ("workflows:read",))):
            [passed] = [e for e in page if (e["data"] or {}).get("node_type") == "condition"]
            assert ({"port", "branch_index"} <= set(passed["data"])) == bool(readable) and passed["data"]["node"] == "c"
            assert readable or "long" not in str(passed)
            # how an approval was settled isn't a condition
            settled = [e["data"].get("port") for e in page if (e["data"] or {}).get("node_type") == "approval"]
            assert A in settled


def test_who_may_review_them_is_asked_once_and_of_the_token(desk, monkeypatch):  # noqa: F811
    start(desk, branching())
    asked = []
    monkeypatch.setattr(audit_repo, "readable_responses", lambda db, ids, **by_: asked.append((set(ids), by_)) or set())
    events(desk)
    [(ids, by_)] = asked
    assert ids == {500} and (by_["organisation_id"], by_["every_form"], by_["reader_id"]) == (ORG, False, 8)
    # their units: what they ask for of the database can be asked
    db = Rows()
    REAL_READABLE(db, {500}, **{**by_, "conditions": reviewer_conditions(
        EmployeePrincipal(id=8, jti="", organisation_id=ORG, assigned_unit_ids=[40]))})
    assert len(by_["conditions"]) == 1 and "IN (40)" in db.asked[0]


def test_the_query_for_them_keeps_to_the_organisation():
    for every_form in (True, False):
        db = Rows([500])
        found = audit_repo.readable_responses(
            db, {500}, organisation_id=ORG, every_form=every_form, reader_id=8, conditions=[])
        assert found == {500} and "submissions.organisation_id = 10 AND forms.organisation_id = 10" in db.asked[0]
        assert "submissions.user_id IS DISTINCT FROM 8" in db.asked[0]
        assert ("forms.created_by = 8" in db.asked[0]) is not every_form
    db = Rows()
    assert audit_repo.readable_responses(db, (), organisation_id=ORG, every_form=True, reader_id=8, conditions=[]) == set()
    assert db.asked == []


# --- E6: after a form is published ----------------------------------------------------------

READER = employee_token(id=1, organisation_id=ORG, permissions=["workflows:read"])


@pytest.fixture
def affected(monkeypatch):
    """Workflows 1 (fine), 2 (something to fix) and 3 (another form), all live.
    The list: which were checked."""
    docs = {1: straight(), 2: straight(), 3: document(node("e", "end"), links=[("t", "next", "e")], form_id=8)}
    asked = []

    def live(db, organisation_id):
        return [
            (SimpleNamespace(id=i, name=f"W{i}", organisation_id=ORG), SimpleNamespace(document=doc))
            for i, doc in docs.items() if organisation_id == ORG
        ]

    def check(db, doc, *, organisation_id, workflow_id, publisher, shared):
        assert publisher is None  # they run already, whoever asks
        asked.append((organisation_id, workflow_id))
        return [checks._issue("rule_unknown_question", doc.nodes[0], "config.filter", key="gone")] if workflow_id == 2 else []

    monkeypatch.setattr(workflows_repo, "live_versions", live)
    monkeypatch.setattr(checks, "check", check)
    monkeypatch.setattr(forms_repo, "names_in_organisation", lambda db, ids, organisation_id: {
        i: "Leave" for i in ids if (organisation_id, i) in {(ORG, 7), (OTHER, 70)}})
    return asked


def test_the_live_workflows_a_form_breaks(client, affected):
    res = client.get("/workflows/affected-by-form/7", headers=READER)
    assert res.status_code == 200, res.text
    [one] = res.json()["workflows"]
    assert (one["id"], one["name"], one["issues"][0]["code"]) == (2, "W2", "workflow_checks.rule_unknown_question")
    assert one["issues"][0]["field"] == "config.filter" and res.json()["dashboards"] == []
    assert affected == [(ORG, 1), (ORG, 2)]


def test_another_organisation_s_form_is_a_404(client, affected):
    for form_id in (70, 999):
        res = client.get(f"/workflows/affected-by-form/{form_id}", headers=READER)
        assert (res.status_code, res.json()["error"]) == (404, "forms.not_found")
    assert affected == []


def test_the_dashboards_a_form_breaks(client, boards, affected, monkeypatch):  # noqa: F811
    asked = []

    def on_form(db, organisation_id, form_id):
        asked.append((organisation_id, form_id))
        return [d for d in boards.dashboards.values() if d.organisation_id == organisation_id and form_id in d.form_ids]

    monkeypatch.setattr(dashboards_repo, "dashboards_on_form", on_form)
    create(client, widget("a", 7, dimensions=by("answers.one7")), widget("b", 9, y=4), name="Broken")
    create(client, widget("a", 7), name="Fine")
    create(client, widget("a", 9, dimensions=by("answers.one9")), name="Another form")

    def broken(*permissions, id=90, **more):
        res = client.get("/workflows/affected-by-form/7", headers=who(id, "workflows:read", *permissions, **more))
        assert res.status_code == 200, res.text
        return res.json()["dashboards"]

    assert broken("dashboards:read", is_admin=True) == []
    form = boards.forms[7]
    form.fields = [f for f in form.fields if f.key != "one7"]
    republish(form)
    assert broken("dashboards:read", is_admin=True) == [{"id": 1, "name": "Broken"}]
    assert broken("dashboards:read", id=1) == [{"id": 1, "name": "Broken"}]  # who made the form
    # without the permission, or without seeing the form: nothing, and nothing is looked for
    asked.clear()
    assert broken(is_admin=True) == broken("dashboards:read", id=92) == [] and asked == []


def test_the_dashboards_query_keeps_to_the_organisation():
    db = Rows()
    assert dashboards_repo.dashboards_on_form(db, ORG, 7) == []
    assert "dashboards.organisation_id = 10 AND 7 = ANY (dashboards.form_ids)" in db.asked[0]
