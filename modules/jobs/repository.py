from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from .model import FailedJob


def add_failed_job(db: Session, job: FailedJob) -> FailedJob:
    db.add(job)
    db.commit()
    return job


def count_failed_since(db: Session, cutoff: datetime) -> int:
    return db.scalar(select(func.count()).select_from(FailedJob).where(FailedJob.failed_at >= cutoff)) or 0


def failed_by_name(db: Session, cutoff: datetime, *, limit: int) -> list[tuple[str, int, datetime]]:
    """Which jobs failed since then, how often and when last. Not why."""
    count = func.count()
    stmt = (
        select(FailedJob.task_name, count, func.max(FailedJob.failed_at))
        .where(FailedJob.failed_at >= cutoff)
        .group_by(FailedJob.task_name)
        .order_by(count.desc(), FailedJob.task_name)
        .limit(limit)
    )
    return [tuple(row) for row in db.execute(stmt)]


def delete_failed_jobs_before(db: Session, cutoff: datetime) -> int:
    result = db.execute(delete(FailedJob).where(FailedJob.failed_at < cutoff))
    db.commit()
    return result.rowcount or 0
