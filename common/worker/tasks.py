"""Celery tasks: one per job in the registry, with the shared retry policy."""

from . import heartbeat
from .base_task import JobTask
from .celery_app import celery_app
from .registry import JOBS

tasks = {
    name: celery_app.task(base=JobTask, name=name)(job.func)
    for name, job in JOBS.items()
}


@celery_app.task(name=heartbeat.WORKER)
def worker_heartbeat() -> None:
    """Shows that a worker takes jobs. Not in the registry: only Celery has a worker."""
    heartbeat.worker_alive()
