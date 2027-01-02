"""Every background job, defined once.

Each job is a plain function that opens its own DB session and calls a
module service. The Celery tasks (tasks.py) and the inline runner
(inline.py) both run these same functions, so switching JOBS_RUNNER changes
who runs a job, not what it does. Jobs must be safe to run more than once.

Jobs work for every organisation, so theirs is a system session. One that
goes through organisations one by one says whose turn it is with
db_scope.organisation_scope.
"""

from dataclasses import dataclass
from typing import Any, Callable, Optional

from loguru import logger

import models  # noqa: F401  -- register all SQLAlchemy mappers
from config import (
    AuditEnv, ConnectorsEnv, DashboardsEnv, EventsEnv, FilesEnv, GradingEnv, NotificationsEnv, RedisEnv, RetentionEnv, WorkflowsEnv,
)
from db import system_session
from modules.audit import chain as audit_chain
from modules.audit import service as audit_service
from modules.connectors import service as connectors_service
from modules.dashboards import files as dashboard_files
from modules.dashboards import snapshots as dashboard_snapshots
from modules.events import service as events_service
from modules.files import service as files_service
from modules.jobs import service as jobs_service
from modules.notifications import service as notifications_service
from modules.retention import service as retention_service
from modules.submissions import service as submissions_service
from modules.workflows import deadlines as workflows_deadlines
from modules.workflows import engine as workflows_engine
from modules.workflows import returns as workflows_returns


@dataclass(frozen=True)
class Job:
    name: str
    func: Callable[..., Any]
    # None means it only runs when dispatched, never on a schedule
    every_seconds: Optional[int] = None


def expire_abandoned_attempts() -> int:
    with system_session() as db:
        count = submissions_service.expire_abandoned_attempts(db)
    if count:
        logger.info("expired {} abandoned attempt(s)", count)
    return count


def purge_failed_jobs() -> int:
    with system_session() as db:
        count = jobs_service.purge_old_failures(db)
    if count:
        logger.info("purged {} old failed job(s)", count)
    return count


def relay_events() -> dict:
    with system_session() as db:
        counts = events_service.relay(db)
    if any(counts.values()):
        logger.info("events relay: {}", counts)
    return counts


def run_workflows() -> dict:
    """Takes the workflow steps that are due (E3.4). The system session only
    finds them: each instance then runs in its own organisation's session."""
    with system_session() as db:
        instances = workflows_engine.due(db)
    counts = workflows_engine.run(instances)
    if any(counts.values()):
        logger.info("workflows: {}", counts)
    return counts


def run_workflow_deadlines() -> dict:
    """Gives back the tasks whose delegation is over (E4.2), then sends the
    reminders and escalations that are due (E3.6). As with the steps, the
    system session only finds them."""
    with system_session() as db:
        over = workflows_returns.due(db)
    returned = workflows_returns.run(over)
    if any(returned.values()):
        logger.info("workflow delegations over: {}", returned)
    with system_session() as db:
        instances = workflows_deadlines.due(db)
    counts = workflows_deadlines.run(instances)
    if any(counts.values()):
        logger.info("workflow deadlines: {}", counts)
    return counts


def purge_old_events() -> int:
    with system_session() as db:
        count = events_service.purge_old_events(db)
    if count:
        logger.info("purged {} old event(s)", count)
    return count


def cleanup_files() -> dict:
    with system_session() as db:
        counts = files_service.cleanup(db)
    if any(counts.values()):
        logger.info("files cleanup: {}", counts)
    return counts


def purge_audit_log() -> dict:
    """Deletes audit entries past their severity's retention (E1.8)."""
    with system_session() as db:
        counts = audit_service.purge(db)
    if counts:
        logger.info("audit purge: {}", counts)
    return counts


def verify_audit_chain() -> dict:
    """Recomputes the hash chain of workflow histories (E4.4)."""
    with system_session() as db:
        counts = audit_chain.verify(db)
    if counts["found"]:
        logger.error("audit chain check: {}", counts)
    return counts


def deliver_notifications() -> dict:
    """Sends due email, SMS, WhatsApp and Slack deliveries (E1.9)."""
    with system_session() as db:
        counts = notifications_service.deliver_due(db)
    if any(counts.values()):
        logger.info("notifications: {}", counts)
    return counts


def purge_notifications() -> dict:
    with system_session() as db:
        counts = notifications_service.purge(db)
    if any(counts.values()):
        logger.info("notifications purge: {}", counts)
    return counts


def deliver_connectors() -> dict:
    """Sends queued customer responses to the organisations' connected
    systems, such as Odoo (T2.10.20)."""
    with system_session() as db:
        counts = connectors_service.deliver_due(db)
    if any(counts.values()):
        logger.info("connectors: {}", counts)
    return counts


def render_dashboard(organisation_id: int, file_id: int) -> str:
    """Draws a PNG or PDF somebody asked for (T4.9.2). Dispatch-only."""
    return dashboard_files.render(organisation_id, file_id)


def take_dashboard_snapshots() -> dict:
    """Takes the snapshots that are due, each as the person it is for (T4.9.4)."""
    with system_session() as db:
        schedules = dashboard_snapshots.due_schedules(db)
    started = dashboard_snapshots.start_all(schedules)
    with system_session() as db:
        snapshots = dashboard_snapshots.due_snapshots(db)
    counts = {"started": started, **dashboard_snapshots.take_all(snapshots)}
    if any(counts.values()):
        logger.info("dashboard snapshots: {}", counts)
    return counts


def purge_dashboards() -> dict:
    """Files, links and snapshots of dashboards whose time is up."""
    with system_session() as db:
        counts = dashboard_snapshots.purge(db)
    if any(counts.values()):
        logger.info("dashboards purge: {}", counts)
    return counts


def apply_retention() -> dict:
    """Deletes or anonymises responses older than their organisation's
    retention period (T2.10.24). Audit entries are never touched."""
    with system_session() as db:
        counts = retention_service.apply_retention(db)
    if any(counts.values()):
        logger.info("retention: {}", counts)
    return counts


def rebuild_results(
    form_id: Optional[int] = None, update_score: bool = False, keep_legacy: bool = False,
) -> dict:
    """Regrades finished submissions and rewrites their answer rows (E1.6).
    Dispatch-only: after a form's answer key is fixed (T2.4.7), or
    `scripts.py results:backfill`."""
    with system_session() as db:
        counts = submissions_service.rebuild_results(
            db, form_id=form_id, update_score=update_score, keep_legacy=keep_legacy,
        )
    logger.info("results rebuilt: {}", counts)
    return counts


def retry_text_grading() -> dict:
    """Marks written answers that came in while the grading model couldn't
    be reached (T2.8.2)."""
    with system_session() as db:
        counts = submissions_service.retry_text_grading(db)
    if any(counts.values()):
        logger.info("text grading retry: {}", counts)
    return counts


def ping() -> str:
    """Smoke test: dispatch("jobs.ping") and watch the log."""
    logger.info("pong")
    return "pong"


JOBS: dict[str, Job] = {
    job.name: job
    for job in (
        Job("submissions.expire_abandoned_attempts", expire_abandoned_attempts,
            RedisEnv.EXPIRY_SWEEP_SECONDS),
        Job("jobs.purge_failed_jobs", purge_failed_jobs, RedisEnv.FAILED_JOB_PURGE_SECONDS),
        # before the relay, like the sweep
        Job("submissions.retry_text_grading", retry_text_grading, GradingEnv.GRADING_RETRY_SECONDS),
        # after the sweep, so the events it emits go out in the same tick
        Job("events.relay", relay_events, EventsEnv.EVENTS_RELAY_SECONDS),
        # after the relay, so a workflow it starts takes its first steps in the same tick
        Job("workflows.run", run_workflows, WorkflowsEnv.WORKFLOWS_RUN_SECONDS),
        # after the steps and before the deliveries, so what it sends goes out in the same tick
        Job("workflows.deadlines", run_workflow_deadlines, WorkflowsEnv.WORKFLOWS_DEADLINE_SECONDS),
        Job("events.purge", purge_old_events, EventsEnv.EVENTS_PURGE_SECONDS),
        Job("files.cleanup", cleanup_files, FilesEnv.FILES_CLEANUP_SECONDS),
        Job("audit.purge", purge_audit_log, AuditEnv.AUDIT_PURGE_SECONDS),
        Job("audit.verify_chain", verify_audit_chain, AuditEnv.AUDIT_VERIFY_SECONDS),
        # before the deliveries, so their messages go out in the same tick
        Job("dashboards.snapshots", take_dashboard_snapshots, DashboardsEnv.DASHBOARD_SNAPSHOTS_SECONDS),
        Job("dashboards.purge", purge_dashboards, DashboardsEnv.DASHBOARD_PURGE_SECONDS),
        Job("dashboards.render", render_dashboard),
        Job("notifications.deliver", deliver_notifications, NotificationsEnv.NOTIFICATIONS_DELIVER_SECONDS),
        Job("notifications.purge", purge_notifications, NotificationsEnv.NOTIFICATIONS_PURGE_SECONDS),
        Job("connectors.deliver", deliver_connectors, ConnectorsEnv.CONNECTORS_DELIVER_SECONDS),
        Job("retention.apply", apply_retention, RetentionEnv.RETENTION_APPLY_SECONDS),
        Job("results.rebuild", rebuild_results),
        Job("jobs.ping", ping),
    )
}
