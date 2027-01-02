"""Row-level security (E3.2): the SQL the migrations send, that no table with
organisation data is left out, and what db:rls-check and db:roles decide.

The policies themselves are Postgres's work, so they're proved by
e2e/rls-curl.sh against a real one; nothing here connects to a database.
"""

import ast
import io
import pathlib
import re
from collections import namedtuple
from contextlib import contextmanager

import pytest
from alembic import command
from alembic.config import Config
from click.testing import CliRunner
from sqlalchemy.engine import make_url

import db_roles
import models  # noqa: F401  registers all models on Base.metadata
import rls_check
import scripts
from common import db_scope
from common.db_scope import organisation_of
from db import Base
from migrations import rls
from modules.submissions.model import Submission
from modules.units.model import Unit
from rls_check import Table

ROOT = pathlib.Path(rls.__file__).resolve().parent.parent
VERSIONS = sorted((ROOT / "migrations" / "versions").glob("*.py"))
BEFORE, SUBMISSIONS, POLICIES, API_ROLES = "6f7a8b9c0d1e", "7a8b9c0d1e2f", "8b9c0d1e2f3a", "9c0d1e2f3a4b"
# tables made after POLICIES: each one's own migration protects it
LATER = {"data_tables", "data_table_rows", "workflows", "workflow_versions", "workflow_instances", "workflow_tasks",
         "business_calendars", "data_sources", "dashboards", "saved_queries", "task_delegations",
         "data_table_versions", "workflow_table_rows", "workflow_sources", "datasets", "dataset_rows",
         "dashboard_shares", "calculated_measures", "dashboard_links", "dashboard_files",
         "dashboard_schedules", "dashboard_snapshots"}


def render(direction: str, start: str, end: str) -> str:
    """The SQL Alembic would send, without connecting."""
    out = io.StringIO()
    config = Config(output_buffer=out)  # no .ini, which would reset the logging of every test
    config.set_main_option("script_location", str(ROOT / "migrations"))
    getattr(command, direction)(config, f"{start}:{end}", sql=True)
    return out.getvalue()


@pytest.fixture(scope="module")
def upgrade() -> str:
    return render("upgrade", BEFORE, POLICIES)


@pytest.fixture(scope="module")
def downgrade() -> str:
    return render("downgrade", POLICIES, BEFORE)


def called(function: str) -> dict[str, ast.Call]:
    """The tables every migration names in rls.protect("...") or rls.grant("...")."""
    found = {}
    for path in VERSIONS:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == function
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "rls"
                and node.args and isinstance(node.args[0], ast.Constant)
            ):
                found[node.args[0].value] = node
    return found


# --- no table is left out --------------------------------------------------------------------


def test_every_table_with_organisation_data_has_a_policy():
    holding = {t.name for t in Base.metadata.tables.values() if "organisation_id" in t.c}
    holding |= {"organisations", *rls.PARENTS}
    missing = holding - set(called("protect"))
    assert not missing, f"call rls.protect() for {sorted(missing)} in the migration that creates them"


def test_every_other_table_is_decided_too():
    # a table that reaches its organisation through a parent has no
    # organisation_id column to give it away
    undecided = set(Base.metadata.tables) - set(called("protect")) - set(called("grant"))
    assert not undecided, f"call rls.protect() or rls.grant() for {sorted(undecided)}"


def test_only_shared_tables_are_readable_without_a_policy(upgrade):
    granted = set(re.findall(r"GRANT [A-Z, ]+ ON public\.(\w+) TO cx_app;", upgrade))
    policed = set(re.findall(r"CREATE POLICY cx_organisation ON public\.(\w+)", upgrade))
    assert granted - policed == rls.SHARED


def test_no_migration_lets_in_supabase_s_own_roles():
    # PUBLIC includes them. A downgrade may give back what was there
    for path in VERSIONS:
        upgrade = path.read_text(encoding="utf-8").split("def downgrade")[0]
        assert not re.search(r"\bTO\s+(PUBLIC|anon|authenticated)\b", upgrade, re.I), path.name


# --- the SQL -----------------------------------------------------------------------------------


def test_a_policy_limits_reads_and_writes_to_the_organisation_set():
    enable, policy, *_ = rls.protect("workflows").split(";\n")
    own = "workflows.organisation_id = (SELECT nullif(current_setting('cx.organisation_id', true), '')::int)"
    assert enable == "ALTER TABLE public.workflows ENABLE ROW LEVEL SECURITY"
    assert policy == f"CREATE POLICY cx_organisation ON public.workflows TO cx_app USING ({own}) WITH CHECK ({own})"


def test_a_table_without_the_column_goes_through_its_parent():
    assert rls.owner_of("form_fields") == (
        "(SELECT forms.organisation_id FROM public.forms WHERE forms.id = form_fields.form_id)"
    )
    assert rls.owner_of("organisations") == "organisations.id"
    for table, (column, parent) in rls.PARENTS.items():
        # looked up for every row, so by the parent's primary key, and never empty
        [key] = Base.metadata.tables[table].c[column].foreign_keys
        assert (key.column.table.name, key.column.name) == (parent, "id")
        assert not Base.metadata.tables[table].c[column].nullable


def test_cx_app_gets_only_the_rights_named():
    sql = rls.protect("audit_events", ("SELECT", "INSERT"))
    assert "GRANT SELECT, INSERT ON public.audit_events TO cx_app;" in sql
    assert "GRANT SELECT, INSERT, UPDATE, DELETE ON public.audit_events TO cx_system;" in sql
    assert "TO cx_app, cx_system'" in sql  # both insert, so both take ids
    assert "cx_app" not in rls.grant("failed_jobs", ())
    assert "TO cx_system'" in rls.protect("connector_links", ("SELECT", "UPDATE"))


def test_the_rights_of_cx_app_on_each_table(upgrade):
    rights = {t: given for given, t in re.findall(r"GRANT ([A-Z, ]+) ON public\.(\w+) TO cx_app;", upgrade)}
    everything = "SELECT, INSERT, UPDATE, DELETE"
    limited = {t: given for t, given in rights.items() if given != everything}
    assert limited == {
        "organisations": "SELECT, UPDATE",
        "role_permissions": "SELECT, INSERT, DELETE",
        "form_versions": "SELECT, INSERT, UPDATE",
        "connector_links": "SELECT, UPDATE",
        "notifications": "SELECT, INSERT, UPDATE",
        "user_identities": "SELECT, DELETE",
        "audit_events": "SELECT, INSERT",
        "event_outbox": "SELECT, INSERT",
        "permissions": "SELECT",
        "subscription_plans": "SELECT",
    }
    none = set(Base.metadata.tables) - set(rights) - LATER
    assert none == {
        "tenants", "tenant_platform_configs", "processed_events", "failed_jobs", "keywords", "mentions",
        "mention_keywords", "mention_notification_rules", "mention_notification_deliveries",
    }
    system = set(re.findall(rf"GRANT {everything} ON public\.(\w+) TO cx_system;", upgrade))
    assert system == set(Base.metadata.tables) - LATER


def test_every_policy_is_for_cx_app_alone(upgrade):
    policies = re.findall(r"CREATE POLICY \w+ ON public\.(\w+) (?:FOR SELECT )?TO (.*?) USING", upgrade)
    assert len(policies) == upgrade.count("CREATE POLICY") == 27
    assert {roles for _, roles in policies} == {"cx_app"}


def test_the_platform_s_file_limits_are_read_only_and_need_an_organisation(upgrade):
    [line] = [line for line in upgrade.splitlines() if "cx_platform_default" in line]
    assert line.startswith("CREATE POLICY cx_platform_default ON public.file_limits FOR SELECT TO cx_app USING")
    assert "file_limits.organisation_id IS NULL AND" in line and line.endswith("IS NOT NULL);")


def test_the_roles_have_no_password_and_no_defaults_for_new_tables(upgrade):
    assert "CREATE ROLE cx_app NOLOGIN NOBYPASSRLS;" in upgrade
    assert "CREATE ROLE cx_system NOLOGIN BYPASSRLS;" in upgrade
    assert "PASSWORD" not in upgrade.upper()
    # a new table that forgets its grant has to fail
    assert "DEFAULT PRIVILEGES" not in upgrade.upper()


def test_submissions_are_filled_before_the_column_is_required(upgrade):
    steps = [
        "SET LOCAL lock_timeout", "ADD COLUMN organisation_id integer;", "UPDATE public.submissions",
        "ALTER COLUMN organisation_id SET NOT NULL", "CREATE INDEX ix_submissions_organisation_id",
        "BEFORE INSERT OR UPDATE OF form_id, organisation_id ON public.submissions",
        "ALTER TABLE public.submissions ENABLE ROW LEVEL SECURITY",
    ]
    places = [upgrade.index(step) for step in steps]
    assert places == sorted(places)


def test_a_migration_that_loses_its_connection_lets_the_tables_go(upgrade, downgrade):
    for sql in (upgrade, downgrade):
        assert sql.count("SET LOCAL lock_timeout") == sql.count("SET LOCAL idle_in_transaction_session_timeout") == 2


def test_deleting_a_unit_leaves_its_assignments_to_the_database():
    """Clearing their unit first would break the policy, which goes through
    it: an error instead of "still in use"."""
    assert Unit.assignments.property.passive_deletes == "all"


def test_the_app_never_sends_a_submission_s_organisation():
    # the trigger works it out; an insert that named it would only be overruled
    assert "organisation_id" not in str(Submission.__table__.insert().values(form_id=1))


def test_the_downgrade_takes_back_everything(upgrade, downgrade):
    for policy, table in re.findall(r"CREATE POLICY (\w+) ON public\.(\w+)", upgrade):
        assert f"DROP POLICY {policy} ON public.{table};" in downgrade
    for table in re.findall(r"ALTER TABLE public\.(\w+) ENABLE ROW", upgrade):
        assert f"ALTER TABLE public.{table} DISABLE ROW LEVEL SECURITY;" in downgrade
    # a role that still has rights can't be dropped
    order = ["REVOKE ALL ON ALL TABLES", "REVOKE ALL ON ALL SEQUENCES", "REVOKE ALL ON SCHEMA", "DROP ROLE cx_app",
             "DROP ROLE cx_system", "DROP TRIGGER submissions_set_organisation", "DROP FUNCTION", "DROP COLUMN"]
    places = [downgrade.index(step) for step in order]
    assert places == sorted(places)


# --- Supabase's own API roles --------------------------------------------------------------------


def for_api_roles(sql: str) -> list[str]:
    """What is run for each of the two that exists: nothing is outside the
    loop, so a database without them is left alone."""
    before, block = sql.split("DO $$")
    assert "'500ms'" in before and "'5s'" in before and "REVOKE" not in before and "GRANT" not in before
    [roles] = re.findall(r"FROM pg_roles WHERE rolname IN \((.*?)\) LOOP", block)
    assert roles == "'anon', 'authenticated'"
    loop, after = block.split("LOOP", 1)[1].split("END LOOP")
    assert "REVOKE" not in after and "GRANT" not in after
    lines = [line.strip() for line in loop.strip().splitlines()]
    assert all(re.fullmatch(r"EXECUTE '[^']+ ' \|\| api_role;", line) for line in lines)
    return [line[len("EXECUTE '"):-len(" ' || api_role;")] for line in lines]


def test_supabase_s_api_roles_lose_every_right():
    sql = render("upgrade", POLICIES, API_ROLES)
    assert for_api_roles(sql) == [
        "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM",
        "REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM",
        # they would keep running functions through PUBLIC
        "REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC,",
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM",
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM",
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON FUNCTIONS FROM",
    ]
    assert not re.search(r"service_role|storage|auth\.|cx_app|cx_system", sql)


def test_and_the_downgrade_gives_back_each_one():
    taken = for_api_roles(render("upgrade", POLICIES, API_ROLES))
    given = for_api_roles(render("downgrade", API_ROLES, POLICIES))
    assert sorted(given) == sorted(sql.replace("REVOKE", "GRANT").replace("FROM", "TO") for sql in taken)


# --- db:rls-check: what counts as a problem ----------------------------------------------------


def table(name="forms", **changes) -> Table:
    data = dict(name=name, has_organisation=True, secured=True, owned=False, readable=True,
                policies={"cx_organisation": ["cx_app"]})
    return Table(**{**data, **changes})


def test_a_protected_table_is_fine():
    assert rls_check.setup_problems([table()], []) == []


@pytest.mark.parametrize("changes, problem", [
    (dict(secured=False), "row-level security is off"),
    (dict(policies={}), "no policy"),
    (dict(owned=True), "owns it"),
    (dict(policies={"open": ["public"]}), "policy open is for public, not only cx_app"),
    (dict(policies={"cx_organisation": ["cx_app", "anon"]}), "is for cx_app, anon"),
    (dict(policies={"cx_organisation": ["cx_app"], "extra": ["cx_app"]}), "policy extra isn't one of ours"),
    (dict(loose=["cx_organisation"]), "doesn't hold writes to the rows it shows"),
])
def test_what_is_wrong_with_a_table(changes, problem):
    [found] = rls_check.setup_problems([table(**changes)], [])
    assert found.startswith("forms: ") and problem in found


@pytest.mark.parametrize("name", ["organisations", "form_fields"])
def test_tables_without_the_column_are_checked_too(name):
    found = rls_check.setup_problems([table(name, has_organisation=False, secured=False, policies={})], [])
    assert len(found) == 2


def test_a_table_nobody_decided_about():
    unknown = dict(has_organisation=False, secured=False, policies={})
    [found] = rls_check.setup_problems([table("workflow_steps", **unknown)], [])
    assert "no policy says whose rows" in found
    assert rls_check.setup_problems([table("workflow_steps", **{**unknown, "readable": False})], []) == []
    assert rls_check.setup_problems([table("permissions", **unknown)], []) == []
    # shared by every organisation, so none may change it
    for name in ("permissions", "workflow_steps"):
        [found] = rls_check.setup_problems([table(name, **{**unknown, "readable": name == "permissions"}, writable=True)], [])
        assert "no policy says whose rows it may change" in found


def test_only_file_limits_has_a_second_policy():
    both = {"cx_organisation": ["cx_app"], "cx_platform_default": ["cx_app"]}
    assert rls_check.setup_problems([table("file_limits", policies=both)], []) == []
    assert len(rls_check.setup_problems([table("forms", policies=both)], [])) == 1


def test_a_role_that_ignores_policies():
    [found] = rls_check.setup_problems([], ["postgres"])
    assert "ignores every policy" in found and "postgres" in found


def test_supabase_s_api_roles_may_have_no_rights():
    assert rls_check.api_role_problems({}) == []
    names = ["alembic_version", "assignments", "customers", "employees", "failed_jobs", "forms"]
    assert rls_check.api_role_problems({"authenticated": ["forms"], "anon": names}) == [
        "anon, a role of Supabase's own API, still has rights on 6 public table(s) or function(s): "
        "alembic_version, assignments, customers, employees, failed_jobs...",
        "authenticated, a role of Supabase's own API, still has rights on 1 public table(s) or function(s): forms",
    ]


def test_rows_seen_with_no_organisation_set():
    assert rls_check.unscoped_problems({"forms": {}, "units": {7: 0}}) == []
    [found] = rls_check.unscoped_problems({"forms": {7: 2, None: 1}})
    assert found == "forms: 3 row(s) visible with no organisation set"


def test_an_organisation_sees_exactly_its_own_rows():
    expected = {"forms": {7: 2, 8: 5}, "file_limits": {7: 1, None: 3}}
    assert rls_check.scoped_problems(7, {"forms": {7: 2}, "file_limits": {7: 1, None: 3}}, expected) == []
    # another organisation's, and rows of none, are both somebody else's
    assert rls_check.scoped_problems(7, {"forms": {7: 2, 8: 5, None: 1}, "file_limits": {7: 1}}, expected) == [
        "forms: organisation 7 sees 6 row(s) that aren't its own",
    ]
    # a policy that hides too much is a fault as well
    assert rls_check.scoped_problems(7, {"file_limits": {7: 1}}, expected) == [
        "forms: organisation 7 sees 0 of its 2 row(s)",
    ]


# --- db:rls-check: reading ---------------------------------------------------------------------


class FakePostgres:
    """Two organisations with a form each. Answers the check's queries, and
    applies the policy when it reads as cx_app, unless `leaks`."""

    ROWS = {7: 1, 8: 1}

    def __init__(self, *, leaks=False, sees_all=True, role=True, open_to=()):
        self.leaks, self.sees_all, self.role, self.open_to = leaks, sees_all, role, open_to
        self.info = {db_scope.SYSTEM: True}
        self.sent, self.as_app, self.rollbacks = [], False, 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def rollback(self):
        self.rollbacks += 1

    def execute(self, statement, params=None):
        sql = str(statement)
        self.sent.append(sql)
        if "SET LOCAL ROLE" in sql:
            self.as_app = True
        elif "current_user" in sql:
            return self.answer("name sees_all", ("postgres", self.sees_all))
        elif sql == rls_check._TABLES:
            return self.answer("name has_organisation secured owned readable writable", ("forms", True, True, False, True, True))
        elif sql == rls_check._POLICIES:
            return self.answer("name policy roles loose", ("forms", "cx_organisation", ["cx_app"], False))
        elif sql == rls_check._BYPASSING:
            return self.answer("rolname")
        elif sql == rls_check._API_ROLES:
            return self.answer("role name", *[(role, "forms") for role in self.open_to])
        elif sql.startswith("SELECT 1 FROM pg_roles"):
            return self.answer("found", *([(1,)] if self.role else []))
        elif sql.startswith("SELECT id FROM public.organisations"):
            return self.answer("id", (7,), (8,))
        elif sql == rls_check.counts_sql(["forms"]):
            mine = organisation_of(self)
            rows = self.ROWS if self.leaks or not self.as_app else {k: v for k, v in self.ROWS.items() if k == mine}
            return self.answer("name organisation_id visible", *[("forms", k, v) for k, v in rows.items()])

    @staticmethod
    def answer(columns, *rows):
        Row = namedtuple("Row", columns)
        Row._mapping = property(lambda self: self._asdict())

        class Result(list):
            one = lambda self: self[0]
            scalar = lambda self: self[0][0] if self else None
            scalars = lambda self: Result(row[0] for row in self)
            all = lambda self: list(self)

        return Result(Row(*row) for row in rows)


@pytest.fixture
def checked(monkeypatch):
    def run(**how):
        postgres = FakePostgres(**how)
        monkeypatch.setattr(rls_check, "SystemSession", lambda bind: postgres)
        return postgres, rls_check.run(None)

    return run


def test_a_sound_database_passes(checked):
    postgres, report = checked()
    assert report.problems == []
    # as cx_app: with nothing set, for each organisation, and with nothing set again
    assert postgres.sent[postgres.sent.index("SET LOCAL ROLE cx_app"):].count(rls_check.counts_sql(["forms"])) == 4


def test_the_check_can_only_read(checked):
    postgres, _ = checked()
    assert postgres.sent[0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
    assert postgres.rollbacks == 1
    changes = re.compile(r"\b(INSERT|UPDATE|DELETE|ALTER|CREATE|DROP|GRANT|REVOKE)\b")
    # not in quotes, where it names a right it asks about
    assert not [sql for sql in postgres.sent if changes.search(re.sub("'[^']*'", "''", sql))]


def test_it_is_rolled_back_when_it_fails(monkeypatch):
    class Broken(FakePostgres):
        def execute(self, statement, params=None):
            if self.sent:
                raise RuntimeError("the connection dropped")
            return super().execute(statement, params)

    postgres = Broken()
    monkeypatch.setattr(rls_check, "SystemSession", lambda bind: postgres)
    with pytest.raises(RuntimeError):
        rls_check.run(None)
    assert postgres.rollbacks == 1


def test_a_policy_that_does_not_bite_is_found(checked):
    _, report = checked(leaks=True)
    assert "forms: 2 row(s) visible with no organisation set" in report.problems
    assert "forms: organisation 7 sees 1 row(s) that aren't its own" in report.problems


def test_a_table_open_to_supabase_s_api_is_found(checked):
    # as every table is before migration 9c0d1e2f3a4b
    _, report = checked(open_to=["anon", "authenticated"])
    assert [problem.split(",")[0] for problem in report.problems] == ["anon", "authenticated"]


def test_functions_are_looked_at_too():
    # a new one is open to everyone until its migration says otherwise
    assert "has_function_privilege(r.oid, p.oid, 'EXECUTE')" in rls_check._API_ROLES


def test_it_needs_a_role_that_sees_everything(checked):
    # signed in as cx_app it would count nothing, and find nothing wrong
    _, report = checked(sees_all=False)
    [problem] = report.problems
    assert "MIGRATIONS_DATABASE_URL" in problem


def test_before_the_migration(checked):
    _, report = checked(role=False)
    assert report.problems == ["the role cx_app doesn't exist: apply the migrations first"]


@pytest.mark.parametrize("problems, exit_code", [([], 0), (["forms: no policy"], 1)])
def test_the_command_exits_1_on_any_problem(monkeypatch, problems, exit_code):
    monkeypatch.setattr(rls_check, "run", lambda owner: rls_check.Report(problems=problems))
    result = CliRunner().invoke(scripts.cli, ["db:rls-check"])
    assert result.exit_code == exit_code
    assert ("PROBLEM  forms: no policy" in result.output) is bool(problems)


# --- db:roles ----------------------------------------------------------------------------------

URL = "postgresql+psycopg2://postgres.abcdef:old-secret@pooler.example.com:5432/postgres?sslmode=require"


def test_the_pooler_s_username_keeps_the_project():
    url = make_url(db_roles.url_for(URL, "cx_app", "new-secret"))
    assert (url.username, url.password) == ("cx_app.abcdef", "new-secret")
    assert (url.host, url.port, url.database, url.query["sslmode"]) == (
        "pooler.example.com", 5432, "postgres", "require",
    )
    # already switched over, or not through the pooler
    assert make_url(db_roles.url_for(URL.replace("postgres.", "cx_app."), "cx_system", "x")).username == "cx_system.abcdef"
    assert make_url(db_roles.url_for("postgresql://postgres:x@localhost/cx", "cx_app", "x")).username == "cx_app"


def test_the_password_verifier():
    # the example of RFC 7677
    import base64

    assert db_roles.verifier("pencil", base64.b64decode("W22ZaJ0SNY7soEsUEjb6gQ==")) == (
        "SCRAM-SHA-256$4096:W22ZaJ0SNY7soEsUEjb6gQ==$"
        "WG5d8oPm3OtcPnkdi4Uo7BkeZkBFzpcXkuLmtbsT4qY=:wfPLwcE6nTWhTAmQ7tl2KeoiWGPlZqQxSrmfPwDl2dU="
    )
    assert db_roles.verifier("pencil") != db_roles.verifier("pencil")


class FakeOwner:
    def __init__(self, error=None):
        self.sent, self.committed, self.error = [], False, error

    @contextmanager
    def begin(self):
        yield self
        if self.error:
            raise self.error
        self.committed = True

    def execute(self, statement, params):
        self.sent.append((str(statement), params))


def passwords_in(file) -> list[str]:
    urls = [line.split("=", 1)[1] for line in file.read_text().splitlines() if not line.startswith("#")]
    return [make_url(url).password for url in urls]


def test_both_roles_can_sign_in_and_the_urls_are_in_the_file(tmp_path):
    owner, file = FakeOwner(), tmp_path / "db-roles" / ".env"
    db_roles.set_logins(owner, URL, file)
    assert owner.committed
    assert [sql for sql, _ in owner.sent] == [
        "ALTER ROLE cx_app LOGIN PASSWORD :verifier", "ALTER ROLE cx_system LOGIN PASSWORD :verifier",
    ]
    text = file.read_text()
    assert "\nDATABASE_URL=postgresql+psycopg2://cx_app.abcdef:" in text
    assert "\nSYSTEM_DATABASE_URL=postgresql+psycopg2://cx_system.abcdef:" in text
    first, second = passwords_in(file)
    assert first != second and min(len(first), len(second)) >= 40
    # the database (and its log) gets only what it stores, never the password
    assert not any(p in str(owner.sent) for p in (first, second, "old-secret"))


def test_a_failure_shows_no_password_and_leaves_no_file(tmp_path):
    file = tmp_path / "db-roles" / ".env"
    seen = []

    class Leaky(Exception):
        def __str__(self):
            return " ".join(seen)

    class Owner(FakeOwner):
        def execute(self, statement, params):
            super().execute(statement, params)
            seen.append(params["verifier"])

    with pytest.raises(db_roles.RolesError) as raised:
        db_roles.set_logins(Owner(error=Leaky()), URL, file)
    assert str(raised.value) == "couldn't set the passwords (Leaky)"
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert not file.exists()


def test_the_command_asks_first_and_prints_no_password(monkeypatch, tmp_path):
    owner, file = FakeOwner(), tmp_path / "db-roles" / ".env"
    monkeypatch.setattr(scripts, "_owner_engine", lambda: owner)
    monkeypatch.setattr(scripts, "DATABASE_URL", URL)
    monkeypatch.setattr(db_roles.set_logins, "__defaults__", (file,))
    refused = CliRunner().invoke(scripts.cli, ["db:roles"], input="n\n")
    assert refused.exit_code == 1 and owner.sent == [] and not file.exists()
    done = CliRunner().invoke(scripts.cli, ["db:roles", "--yes"])
    assert done.exit_code == 0 and owner.committed
    assert not any(password in done.output for password in [*passwords_in(file), "old-secret"])


def test_git_ignores_the_file():
    assert db_roles.FILE.name in (ROOT / ".gitignore").read_text().splitlines()
