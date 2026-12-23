import code
import os

import click
import uvicorn
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, bindparam, create_engine, select, text

import models  # noqa: F401  registers all models on Base.metadata
from db import Base
from db import DATABASE_URL, SystemSession, engine, system_engine
from modules.auth.service import hash_password
from modules.customers.model import Customer
from modules.employees.model import Employee
from modules.organisations.model import Organisation
from modules.roles.service import seed_default_roles
from modules.subscriptions.model import SubscriptionPlan
from modules.units.model import Unit


def _alembic_cfg() -> Config:
    return Config("alembic.ini")


def _owner_engine() -> Engine:
    """Signed in as the tables' owner, as migrations are (migrations/env.py)."""
    return create_engine(os.getenv("MIGRATIONS_DATABASE_URL") or DATABASE_URL, future=True, hide_parameters=True)


@click.group()
def cli():
    """cx-api management commands."""


@cli.command("dev")
@click.option("--host", default="127.0.0.1")
@click.option("--port", default=8000, type=int)
@click.option("--reload/--no-reload", default=True)
def dev(host: str, port: int, reload: bool):
    """Run the FastAPI dev server."""
    uvicorn.run("main:app", host=host, port=port, reload=reload)


@cli.command("db:ping")
def db_ping():
    """Verify both database connections (DATABASE_URL and SYSTEM_DATABASE_URL)."""
    for each in (engine, system_engine):
        with each.connect() as conn:
            conn.execute(text("SELECT 1"))
        click.echo(f"OK — connected to {each.url}")


@cli.command("db:create")
def db_create():
    """Create all tables from SQLAlchemy metadata."""
    Base.metadata.create_all(_owner_engine())
    click.echo("Tables created.")


@cli.command("db:drop")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
def db_drop(yes: bool):
    """Drop all tables."""
    if not yes:
        click.confirm("Drop ALL tables? This is destructive.", abort=True)
    Base.metadata.drop_all(_owner_engine())
    click.echo("Tables dropped.")


@cli.command("db:reset")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
def db_reset(yes: bool):
    """Drop and recreate all tables."""
    if not yes:
        click.confirm("Reset database (drop + create)?", abort=True)
    owner = _owner_engine()
    Base.metadata.drop_all(owner)
    Base.metadata.create_all(owner)
    click.echo("Database reset.")


@cli.command("db:tables")
def db_tables():
    """List tables registered on Base.metadata."""
    for name in sorted(Base.metadata.tables):
        click.echo(name)


@cli.command("db:migrate")
@click.option("-m", "--message", required=True, help="Short description of the change.")
@click.option("--empty", is_flag=True, help="Create an empty revision (no autogenerate).")
def db_migrate(message: str, empty: bool):
    """Generate a new migration from model changes."""
    command.revision(_alembic_cfg(), message=message, autogenerate=not empty)


@cli.command("db:upgrade")
@click.argument("revision", default="head")
def db_upgrade(revision: str):
    """Apply migrations up to REVISION (default: head)."""
    command.upgrade(_alembic_cfg(), revision)


@cli.command("db:downgrade")
@click.argument("revision", default="-1")
def db_downgrade(revision: str):
    """Roll back to REVISION (default: -1, one step back)."""
    command.downgrade(_alembic_cfg(), revision)


@cli.command("db:current")
def db_current():
    """Show the current migration revision in the database."""
    command.current(_alembic_cfg(), verbose=True)


@cli.command("db:history")
def db_history():
    """List all migration revisions."""
    command.history(_alembic_cfg(), verbose=True)


@cli.command("db:stamp")
@click.argument("revision", default="head")
def db_stamp(revision: str):
    """Mark the database as being at REVISION without running migrations."""
    command.stamp(_alembic_cfg(), revision)


@cli.command("db:rls-check")
def db_rls_check():
    """Check that row-level security keeps organisations apart. Only reads;
    exits 1 if anything is wrong."""
    import rls_check

    click.echo(f"the API signs in as {engine.url.username}")
    report = rls_check.run(_owner_engine())
    for note in report.notes:
        click.echo(note)
    for problem in report.problems:
        click.echo(f"PROBLEM  {problem}")
    if report.problems:
        raise SystemExit(1)
    click.echo("OK — no organisation sees another's rows")


@cli.command("db:roles")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
def db_roles(yes: bool):
    """Give cx_app and cx_system a new password each, and write their URLs to
    db-roles/.env (git ignores it)."""
    import db_roles as roles

    if not yes:
        click.confirm("Set new passwords for cx_app and cx_system? Anything using the old ones stops working.", abort=True)
    try:
        roles.set_logins(_owner_engine(), DATABASE_URL)
    except roles.RolesError as exc:
        raise click.ClickException(str(exc))
    click.echo(f"Done. The two URLs are in {roles.FILE}")


@cli.command("db:seed")
def db_seed():
    """Seed dummy data for local login (organisation, units, roles, employees, customer)."""
    db = SystemSession()
    try:
        plan = db.execute(
            select(SubscriptionPlan).where(SubscriptionPlan.name == "Pro")
        ).scalar_one_or_none()
        if plan is None:
            plan = SubscriptionPlan(name="Pro", benefits="All features included")
            db.add(plan)
            db.flush()

        org = db.execute(
            select(Organisation).where(Organisation.name == "Acme Corp")
        ).scalar_one_or_none()
        if org is None:
            org = Organisation(
                name="Acme Corp",
                industry="Technology",
                contact_info="contact@acme.com",
                subscription_plan_id=plan.id,
            )
            db.add(org)
            db.flush()

        def upsert_unit(name, type_, parent_id=None):
            existing = db.execute(
                select(Unit).where(Unit.organisation_id == org.id, Unit.name == name)
            ).scalar_one_or_none()
            if existing:
                return existing
            unit = Unit(
                name=name,
                type=type_,
                organisation_id=org.id,
                parent_unit_id=parent_id,
                is_active=True,
            )
            db.add(unit)
            db.flush()
            return unit

        hq = upsert_unit("Headquarters", "company")
        engineering = upsert_unit("Engineering", "department", hq.id)
        sales = upsert_unit("Sales", "department", hq.id)
        upsert_unit("Backend Team", "team", engineering.id)
        upsert_unit("Frontend Team", "team", engineering.id)

        # Same default roles every new organisation gets (modules/roles/permissions.py).
        roles = {r.name: r for r in seed_default_roles(db, organisation_id=org.id)}
        admin_role, manager_role, agent_role = roles["admin"], roles["manager"], roles["agent"]

        def upsert_employee(
            *, email, username, first, last, role, unit, manager_id=None, platform_admin=False
        ):
            existing = db.execute(
                select(Employee).where(Employee.email == email)
            ).scalar_one_or_none()
            if existing:
                return existing
            employee = Employee(
                first_name=first,
                last_name=last,
                username=username,
                email=email,
                password=hash_password("Password123!"),
                is_active=True,
                is_platform_admin=platform_admin,
                organisation_id=org.id,
                unit_id=unit.id if unit else None,
                role_id=role.id,
                manager_id=manager_id,
            )
            db.add(employee)
            db.flush()
            return employee

        admin = upsert_employee(
            email="admin@acme.com",
            username="admin",
            first="Ada",
            last="Admin",
            role=admin_role,
            unit=hq,
        )
        manager = upsert_employee(
            email="manager@acme.com",
            username="manager",
            first="Mike",
            last="Manager",
            role=manager_role,
            unit=engineering,
            manager_id=admin.id,
        )
        upsert_employee(
            email="agent@acme.com",
            username="agent",
            first="Alice",
            last="Agent",
            role=agent_role,
            unit=engineering,
            manager_id=manager.id,
        )
        upsert_employee(
            email="sales@acme.com",
            username="sales",
            first="Sam",
            last="Sales",
            role=agent_role,
            unit=sales,
            manager_id=admin.id,
        )
        # Platform admin: runs organisations and tenants. Also Acme's org admin
        # so the app has something to show them.
        upsert_employee(
            email="platform@acme.com",
            username="platform",
            first="Pat",
            last="Platform",
            role=admin_role,
            unit=hq,
            platform_admin=True,
        )

        # Customers don't log in; they answer Acme's forms by public link.
        customer = db.execute(
            select(Customer).where(
                Customer.organisation_id == org.id, Customer.email == "customer@acme.com"
            )
        ).scalar_one_or_none()
        if customer is None:
            db.add(
                Customer(
                    organisation_id=org.id,
                    first_name="Carl",
                    last_name="Customer",
                    email="customer@acme.com",
                    phone="+10000000000",
                )
            )

        db.commit()

        click.echo("Seed complete. Login credentials (password = Password123!):")
        click.echo("  Employees:")
        click.echo("    admin@acme.com    (admin)")
        click.echo("    manager@acme.com  (manager)")
        click.echo("    agent@acme.com    (agent)")
        click.echo("    sales@acme.com    (agent)")
        click.echo("    platform@acme.com (admin + platform admin)")
        click.echo("  Customer (no login; answers by public link):")
        click.echo("    customer@acme.com")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@cli.command("db:seed-leave")
def db_seed_leave():
    """Seed the "Leave Demo" organisation for the leave-request workflow
    (units, roles, employees, form). Run again, it changes nothing."""
    import seed_leave

    db = SystemSession()
    try:
        if seed_leave.seed(db):
            click.echo(f"{seed_leave.ORG_NAME} seeded.")
        else:
            click.echo(f"{seed_leave.ORG_NAME} is already there: nothing changed. It was seeded with:")
        for line in seed_leave.summary():
            click.echo(line)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@cli.command("password-reset:link")
@click.argument("email")
def password_reset_link(email: str):
    """Print the newest password reset link queued for EMAIL (for e2e tests,
    which have no inbox). Prints nothing, and exits 1, if there is none."""
    from config import NotificationsEnv

    db = SystemSession()
    try:
        link = db.execute(
            text(
                "SELECT link FROM notification_deliveries WHERE template = 'password.reset' "
                "AND lower(address) = lower(:a) ORDER BY id DESC LIMIT 1"
            ),
            {"a": email},
        ).scalar()
    finally:
        db.close()
    if not link:
        raise SystemExit(1)
    click.echo(NotificationsEnv.APP_URL + link if link.startswith("/") else link)


@cli.command("platform-admin")
@click.argument("email")
@click.option("--revoke", is_flag=True, help="Remove the flag instead of granting it.")
def platform_admin(email: str, revoke: bool):
    """Grant (or --revoke) platform admin to an employee by email.

    Deliberately CLI-only: no API endpoint sets this flag. The employee must
    log in again for the change to reach their token.
    """
    db = SystemSession()
    try:
        employee = db.execute(
            select(Employee).where(Employee.email == email)
        ).scalar_one_or_none()
        if employee is None:
            raise click.ClickException(f"No employee with email {email}")
        from modules.audit import service as audit

        before = audit.snapshot(employee)
        employee.is_platform_admin = not revoke
        # critical: who holds platform power is the one thing worth alerting on
        audit.record_changes(db, employee, before, data={"via": "cli"})
        db.commit()
        click.echo(f"{email}: is_platform_admin = {employee.is_platform_admin}")
    finally:
        db.close()


# ── E2E isolation fixture (T0.6.1) ───────────────────────────────────────────
# Two throwaway organisations, each with one org admin holding the full default
# admin role. The isolation tests let B attack A's data, so nothing real is at
# risk; --remove deletes both organisations and everything pointing at them.

E2E_ISOLATION_ORGS = {"A": "E2E Isolation Org A", "B": "E2E Isolation Org B"}
E2E_PASSWORD = "Password123!"


def _e2e_isolation_names(tag: str) -> dict[str, str]:
    return {key: f"{name} {tag}".strip() for key, name in E2E_ISOLATION_ORGS.items()}


def _e2e_isolation_remove(db, tag: str = "") -> int:
    ids = [
        r[0]
        for r in db.execute(
            text("SELECT id FROM organisations WHERE name IN :n").bindparams(
                bindparam("n", expanding=True)
            ),
            {"n": list(_e2e_isolation_names(tag).values())},
        )
    ]
    if not ids:
        return 0
    from modules.files import service as files

    stored = files.stored_objects_of_organisations(db, ids)
    p = {"o": ids}
    exp = bindparam("o", expanding=True)

    def run(sql: str) -> None:
        db.execute(text(sql).bindparams(exp), p)

    emp = "SELECT id FROM employees WHERE organisation_id IN :o"
    forms = f"SELECT id FROM forms WHERE organisation_id IN :o OR created_by IN ({emp})"
    units = "SELECT id FROM units WHERE organisation_id IN :o"
    cust = "SELECT id FROM customers WHERE organisation_id IN :o"
    # anything these orgs touched, including rows a leak let them create elsewhere
    run(f"DELETE FROM submissions WHERE form_id IN ({forms}) OR user_id IN ({emp}) OR customer_id IN ({cust})")
    run(f"DELETE FROM assignments WHERE user_id IN ({emp}) OR assigned_by IN ({emp}) OR unit_id IN ({units})")
    run(f"DELETE FROM form_fields WHERE form_id IN ({forms})")
    run(f"DELETE FROM forms WHERE id IN ({forms})")
    run("DELETE FROM tenants WHERE organisation_id IN :o")  # children cascade
    run(f"UPDATE role_permissions SET updated_by = NULL WHERE updated_by IN ({emp})")
    run(f"UPDATE employees SET manager_id = NULL WHERE manager_id IN ({emp})")
    run("DELETE FROM employees WHERE organisation_id IN :o")
    run("DELETE FROM role_permissions WHERE role_id IN (SELECT id FROM roles WHERE organisation_id IN :o)")
    run("DELETE FROM roles WHERE organisation_id IN :o")
    run("UPDATE units SET parent_unit_id = NULL WHERE organisation_id IN :o")
    run("DELETE FROM units WHERE organisation_id IN :o")
    run("UPDATE organisations SET logo_file_id = NULL WHERE id IN :o")
    run("DELETE FROM organisations WHERE id IN :o")  # customers and files cascade
    db.flush()
    files.delete_stored_objects(stored)  # test fixture: no need to wait for the commit
    return len(ids)


@cli.command("e2e:isolation")
@click.option("--remove", is_flag=True, help="Delete the two E2E organisations and their data.")
@click.option("--tag", default="", help="Letters and digits naming a pair of its own, so two suites can run at once.")
def e2e_isolation(remove: bool, tag: str):
    """Create (or --remove) the two-organisation fixture for the isolation
    tests. Prints JSON: {"A": {...}, "B": {...}} with org id, unit id, email."""
    import json

    if tag and not tag.isalnum():
        raise click.BadParameter("letters and digits only", param_hint="--tag")
    suffix = f"-{tag.lower()}" if tag else ""
    db = SystemSession()
    try:
        removed = _e2e_isolation_remove(db, tag)
        db.commit()
        if remove:
            click.echo(f"removed {removed} E2E isolation organisation(s)")
            return
        out = {}
        for key, name in _e2e_isolation_names(tag).items():
            org = Organisation(name=name, industry="E2E")
            db.add(org)
            db.flush()
            roles = {r.name: r for r in seed_default_roles(db, organisation_id=org.id)}
            unit = Unit(name=f"{key} HQ", type="company", organisation_id=org.id, is_active=True)
            db.add(unit)
            db.flush()
            email = f"isolation-{key.lower()}{suffix}@example.com"
            employee = Employee(
                first_name="Iso", last_name=key, username=f"e2e_isolation_{key.lower()}{suffix.replace('-', '_')}",
                email=email, password=hash_password(E2E_PASSWORD), is_active=True,
                organisation_id=org.id, unit_id=unit.id, role_id=roles["admin"].id,
            )
            db.add(employee)
            db.flush()
            out[key] = {"org_id": org.id, "unit_id": unit.id, "employee_id": employee.id, "email": email}
        db.commit()
        click.echo(json.dumps(out))
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@cli.command("results:backfill")
@click.option("--form-id", type=int, default=None, help="Only this form's submissions.")
@click.option(
    "--rescore", is_flag=True,
    help="Also replace stored scores that today's grading rules work out differently.",
)
def results_backfill(form_id, rescore: bool):
    """Write the answer rows and score breakdowns (E1.6) of every finished
    submission from its stored answers. Safe to run again: each run rewrites
    the same rows. Without --rescore, stored scores are never changed."""
    from modules.submissions import service as submissions_service

    db = SystemSession()
    try:
        counts = submissions_service.rebuild_results(db, form_id=form_id, update_score=rescore)
        done = counts["same"] + counts["changed"] + counts["differs"]
        click.echo(f"{done} submission(s): {counts['same']} score unchanged, "
                   f"{counts['changed']} rescored, {counts['differs']} kept a different stored score")
        if counts["differs"]:
            click.echo("  those have answer rows but no breakdown; run with --rescore to regrade them")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@cli.command("events:replay")
@click.argument("event_ids", nargs=-1, type=int)
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
def events_replay(event_ids: tuple[int, ...], yes: bool):
    """Queue failed events again: all of them, or only EVENT_IDS. Lists them
    first, with what would run: handlers that already finished are not run
    again, and ones added since the event are."""
    from modules.events import service as events_service

    db = SystemSession()
    try:
        failed = events_service.failed_events(db, list(event_ids) or None)
        ids = [e.id for e in failed]
        for e in failed:
            click.echo(f"{e.id}  {e.created_at:%Y-%m-%d %H:%M}  {e.event_type}  {e.aggregate_type} {e.aggregate_id}  "
                       f"organisation {e.organisation_id}  {' '.join((e.last_error or '').split())[:200]}")
            click.echo(f"    runs: {', '.join(events_service.unfinished_handlers(db, e)) or 'nothing'}")
        db.rollback()  # no open transaction while waiting for the answer
        others = [str(i) for i in event_ids if i not in ids]
        if others:
            click.echo(f"not failed events, left alone: {', '.join(others)}")
        if not ids:
            click.echo("Nothing to replay.")
            return
        if not yes:
            click.confirm(f"Replay {len(ids)} event(s)?", abort=True)
        click.echo(f"{events_service.replay_failed(db, ids)} event(s) queued again for the next relay run.")
    finally:
        db.close()


@cli.command("grading:download")
def grading_download():
    """Download the grading model to GRADING_MODEL_DIR ahead of time."""
    from common.services.text_scoring import embeddings

    click.echo(embeddings.download())


@cli.command("grading:eval")
@click.option("--worst", type=int, default=5, help="Show this many of the answers graded worst.")
def grading_eval(worst: int):
    """Measure short-answer grading on the labelled answers (T2.8.3). Fails
    when the held-out half falls short. Touches no database."""
    from common.services.text_scoring.evaluation.evaluate import evaluate, shortfalls
    from common.services.text_scoring.scorer import GRADER_VERSION
    from config import GradingEnv
    from modules.submissions import text_grading

    # not a respondent: wait for the download
    GradingEnv.GRADING_MODEL_WAIT_SECONDS = 600
    policy = text_grading.policy_for(None)

    def score(answer: str, reference: str) -> float:
        mark = text_grading.mark(answer, reference, policy)
        if mark.flag == text_grading.UNAVAILABLE:
            raise click.ClickException("the grading model isn't available")
        return mark.share or 0.0

    results = evaluate(score, worst=worst)
    click.echo(f"grader {GRADER_VERSION}, {policy}")
    for r in results:
        click.echo(f"{r.language} {r.split:9} {r.count:4} answers  right {r.right:.2f}  partly {r.partial:.2f}  "
                   f"wrong {r.wrong:.2f}  ranking {r.ranking:.2f}  error {r.error:.2f}")
        for label, given, answer, reference in r.worst:
            click.echo(f"    {label:g} got {given:.2f}: {answer}  <<  {reference}")
    problems = shortfalls(results)
    if problems:
        raise click.ClickException("; ".join(problems))


@cli.command("shell")
def shell():
    """Open a Python REPL with `db` session and models loaded."""
    namespace = {"db": SystemSession(), "engine": engine, "Base": Base, "models": models}
    code.interact(banner="cx-api shell — `db`, `engine`, `Base`, `models` available.", local=namespace)


if __name__ == "__main__":
    cli()
