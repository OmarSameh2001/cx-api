"""Taking turns in a job queue that every organisation shares: the first of
each organisation, then the second of each, and so on. One organisation's
backlog then only makes its own work wait.

It looks at up to `limit` rows of each organisation, never at the whole
backlog. For that the table has an index on (organisation_id, `when`, id) with
the queue's own condition."""

from datetime import datetime
from typing import Any, Sequence

from sqlalchemy import func, select, union_all
from sqlalchemy.orm import InstrumentedAttribute, Session


def _organisations(db: Session, organisation: Any, when: Any, due: Sequence[Any], limit: int) -> list[int]:
    """The organisations with something due, the longest waiting first. Goes
    from one to the next in the index instead of reading every row."""
    first = select(func.min(organisation).label("id")).where(*due).cte("waiting", recursive=True)
    after = select(func.min(organisation)).where(*due, organisation > first.c.id).scalar_subquery()
    waiting = first.union_all(select(after).where(first.c.id.is_not(None)))
    oldest = select(func.min(when)).where(*due, organisation == waiting.c.id).scalar_subquery()
    stmt = select(waiting.c.id).where(waiting.c.id.is_not(None)).order_by(oldest, waiting.c.id).limit(limit)
    return list(db.execute(stmt).scalars().all())


def due_ids(
    db: Session, model: Any, when: InstrumentedAttribute[datetime], due: Sequence[Any], *, limit: int,
) -> list[int]:
    """Up to `limit` ids of the rows of `model` that are `due`, in the order to
    take them: each organisation's by `when`, the organisations in turn. Over
    every organisation: the caller passes a system session."""
    organisation = model.organisation_id
    whose = [organisation == i for i in _organisations(db, organisation, when, due, limit)]
    if model.__table__.c.organisation_id.nullable:
        whose.append(organisation.is_(None))  # what belongs to none takes turns as one more
    if not whose:
        return []
    order = (when, model.id)
    turn = func.row_number().over(order_by=order).label("turn")
    queues = [
        select(model.id.label("id"), when.label("due"), turn).where(*due, its).order_by(*order).limit(limit).subquery()
        for its in whose
    ]
    queue = union_all(*(select(q) for q in queues)).subquery()
    stmt = select(queue.c.id).order_by(queue.c.turn, queue.c.due, queue.c.id).limit(limit)
    return list(db.execute(stmt).scalars().all())
