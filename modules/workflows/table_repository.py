"""Which rows of data tables a run has to do with, and which responses are in
them (E4.3). The rows themselves are modules/data_tables/repository's.

Locks come in one order, for a step and for an erasure: the response, its
instances, the organisation's table work (hold_table_work), then the tables and
rows in data_tables.repository's order. Steps share the third and an erasure
has it alone, so no step is between reading a row and writing what it read
while the response behind it is being erased.
"""

import hashlib
import json
from typing import Any, Iterable, Optional, Sequence

from sqlalchemy import BigInteger, cast, delete, func, literal, or_, select
from sqlalchemy.orm import Session

from modules.data_tables.model import DataTableRow
from modules.submissions.model import Submission
from modules.workflow_tasks.model import WorkflowTask

from .model import WorkflowInstance, WorkflowSource, WorkflowTableRow


# --- locks -----------------------------------------------------------------------


def _key(*parts: Any) -> Any:
    digest = hashlib.sha256(json.dumps(parts).encode()).digest()
    return cast(literal(int.from_bytes(digest[:8], "big", signed=True), BigInteger), BigInteger)


def hold_table_work(db: Session, organisation_id: int, *, alone: bool = False) -> None:
    lock = func.pg_advisory_xact_lock if alone else func.pg_advisory_xact_lock_shared
    db.execute(select(lock(_key("workflow_tables", organisation_id))))


def hold_value(db: Session, table_id: int, column: str, value: Any) -> None:
    """Two runs that look for the same value, to add a row when there is none,
    take turns. Call it with the table held."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)  # 5 and 5.0 are the same value to the database
    db.execute(select(func.pg_advisory_xact_lock(_key("workflow_upsert", table_id, column, value))))


# --- the rows of a run -----------------------------------------------------------


def current_rows(db: Session, instance_id: int, organisation_id: int) -> dict[str, WorkflowTableRow]:
    """The row each of its table steps has now, by node."""
    stmt = select(WorkflowTableRow).where(
        WorkflowTableRow.instance_id == instance_id, WorkflowTableRow.organisation_id == organisation_id,
        WorkflowTableRow.is_current.is_(True),
    )
    return {r.node_id: r for r in db.scalars(stmt)}


def made_by(db: Session, root_id: int, path: str, table_id: int, organisation_id: int) -> Optional[int]:
    """The id of the row that this step made, in whichever run of the family."""
    return db.scalar(select(WorkflowTableRow.row_id).where(
        WorkflowTableRow.root_id == root_id, WorkflowTableRow.path == path, WorkflowTableRow.table_id == table_id,
        WorkflowTableRow.organisation_id == organisation_id, WorkflowTableRow.created.is_(True),
    ))


def is_only_its(db: Session, row: DataTableRow, root_id: int) -> bool:
    """All that a row holds was put there by this family of runs, and no other
    has found it or written in it: to those it goes on being the row it was."""
    if row.updated_by is not None or db.scalar(select(WorkflowTableRow.id).where(
        WorkflowTableRow.row_id == row.id, WorkflowTableRow.organisation_id == row.organisation_id,
        WorkflowTableRow.root_id != root_id,
    ).limit(1)) is not None:
        return False
    theirs = set(db.scalars(
        select(WorkflowSource.name)
        .join(WorkflowTableRow, WorkflowTableRow.id == WorkflowSource.table_row_id)
        .where(
            WorkflowTableRow.row_id == row.id, WorkflowTableRow.organisation_id == row.organisation_id,
            WorkflowTableRow.root_id == root_id, WorkflowSource.name.is_not(None),
        )
    ))
    return row.data.keys() <= theirs


def leave(db: Session, root_id: int, path: str, row_id: int, organisation_id: int) -> None:
    """The row is no longer the one this step made: it makes another. What it
    wrote in this one is still known, and goes when the response is erased."""
    kept = step_row(db, root_id, path, row_id, organisation_id)
    if kept is not None:
        kept.created = False
        db.flush()  # before the other, as a step has made one


def step_row(db: Session, root_id: int, path: str, row_id: int, organisation_id: int) -> Optional[WorkflowTableRow]:
    return db.scalars(select(WorkflowTableRow).where(
        WorkflowTableRow.root_id == root_id, WorkflowTableRow.path == path, WorkflowTableRow.row_id == row_id,
        WorkflowTableRow.organisation_id == organisation_id,
    )).one_or_none()


def let_go(db: Session, instance_id: int, organisation_id: int, *, node_id: Optional[str] = None) -> None:
    """Later rules read no row of this node any more, or of any. What is known
    of the rows stays."""
    for node, row in current_rows(db, instance_id, organisation_id).items():
        if node_id in (None, node):
            row.is_current = False
    db.flush()


# --- the responses behind them ------------------------------------------------------


def add_sources(
    db: Session, organisation_id: int, name: Optional[str], submission_ids: Iterable[int], *,
    table_row_id: Optional[int] = None, instance_id: Optional[int] = None,
) -> None:
    db.add_all(
        WorkflowSource(organisation_id=organisation_id, table_row_id=table_row_id, instance_id=instance_id, name=name,
                       submission_id=i)
        for i in sorted(submission_ids)
    )


def forget_found(db: Session, table_row_id: int, organisation_id: int) -> None:
    """What its row was found by, before it is found anew."""
    db.execute(
        delete(WorkflowSource)
        .where(
            WorkflowSource.table_row_id == table_row_id, WorkflowSource.organisation_id == organisation_id,
            WorkflowSource.name.is_(None),
        )
        .execution_options(synchronize_session=False)
    )


def found_by(db: Session, table_row_id: int, organisation_id: int) -> set[int]:
    return set(db.scalars(select(WorkflowSource.submission_id).where(
        WorkflowSource.table_row_id == table_row_id, WorkflowSource.organisation_id == organisation_id,
        WorkflowSource.name.is_(None),
    )))


def in_column(db: Session, row_id: int, column: str, organisation_id: int) -> set[int]:
    """Whose answers a column of the row holds, whichever run wrote them."""
    return set(db.scalars(
        select(WorkflowSource.submission_id)
        .join(WorkflowTableRow, WorkflowTableRow.id == WorkflowSource.table_row_id)
        .where(
            WorkflowTableRow.row_id == row_id, WorkflowTableRow.organisation_id == organisation_id,
            WorkflowSource.name == column,
        )
    ))


def in_field(db: Session, instance_id: int, name: str, organisation_id: int) -> set[int]:
    return set(db.scalars(select(WorkflowSource.submission_id).where(
        WorkflowSource.instance_id == instance_id, WorkflowSource.organisation_id == organisation_id,
        WorkflowSource.name == name,
    )))


def are_kept(db: Session, submission_ids: set[int], organisation_id: int) -> bool:
    """None of these responses was deleted or anonymised."""
    if not submission_ids:
        return True
    return db.scalar(select(func.count()).select_from(Submission).where(
        Submission.id.in_(sorted(submission_ids)), Submission.organisation_id == organisation_id,
        Submission.anonymised_at.is_(None),
    )) == len(submission_ids)


def subjects_behind(
    db: Session, organisation_id: int, *, row_ids: Iterable[int] = (), fields_of: Optional[int] = None,
    submission_ids: Iterable[int] = (),
) -> set[int]:
    """Who the responses are about that are in these rows, in what another
    workflow gave this run (`fields_of`), or among these."""
    rows = select(WorkflowTableRow.id).where(
        WorkflowTableRow.row_id.in_(sorted(row_ids)), WorkflowTableRow.organisation_id == organisation_id,
    )
    places = [WorkflowSource.table_row_id.in_(rows)]
    if fields_of is not None:  # "== None" would be every source that is in a row
        places.append(WorkflowSource.instance_id == fields_of)
    behind = select(WorkflowSource.submission_id).where(
        WorkflowSource.organisation_id == organisation_id, or_(*places)
    )
    return set(db.scalars(
        select(Submission.subject_employee_id).where(
            Submission.organisation_id == organisation_id, Submission.subject_employee_id.is_not(None),
            or_(Submission.id.in_(behind), Submission.id.in_(sorted(submission_ids))),
        ).distinct()
    ))


def is_form_in_tables(db: Session, form_id: int, organisation_id: int) -> bool:
    """A response of this form is in a row of a data table, and retention
    hasn't been at it."""
    stmt = (
        select(WorkflowSource.id)
        .join(WorkflowTableRow, WorkflowTableRow.id == WorkflowSource.table_row_id)
        .join(Submission, Submission.id == WorkflowSource.submission_id)
        .where(
            WorkflowSource.organisation_id == organisation_id, Submission.organisation_id == organisation_id,
            Submission.form_id == form_id, Submission.anonymised_at.is_(None),
            or_(WorkflowSource.name.is_not(None), WorkflowTableRow.created.is_(True)),
        )
    )
    return db.scalar(stmt.limit(1)) is not None


# --- erasing ------------------------------------------------------------------------


def _asked(submission_ids: Sequence[int], organisation_id: int) -> Any:
    """The runs that one of these responses was a form step of."""
    return select(WorkflowTask.instance_id).where(
        WorkflowTask.organisation_id == organisation_id, WorkflowTask.answer_submission_id.in_(submission_ids),
    )


def _given(submission_ids: Sequence[int], organisation_id: int) -> Any:
    """The runs that another workflow gave something of these responses."""
    return select(WorkflowSource.instance_id).where(
        WorkflowSource.organisation_id == organisation_id, WorkflowSource.instance_id.is_not(None),
        WorkflowSource.submission_id.in_(submission_ids),
    )


def lock_responses(db: Session, submission_ids: Sequence[int], organisation_id: int) -> None:
    """These, and those whose runs have something of them: two runs of a family
    are only changed with their response held (sub_workflows.py)."""
    others = select(WorkflowInstance.submission_id).where(
        WorkflowInstance.organisation_id == organisation_id, WorkflowInstance.submission_id.is_not(None),
        or_(WorkflowInstance.id.in_(_asked(submission_ids, organisation_id)),
            WorkflowInstance.id.in_(_given(submission_ids, organisation_id))),
    )
    db.execute(
        select(Submission.id)
        .where(
            Submission.organisation_id == organisation_id,
            or_(Submission.id.in_(submission_ids), Submission.id.in_(others)),
        )
        .order_by(Submission.id).with_for_update(of=Submission)
    )


def lock_runs(db: Session, submission_ids: Sequence[int], organisation_id: int) -> set[int]:
    """The runs about these responses, locked, and with them those that one of
    these was a form step of. Returns the first."""
    stmt = (
        select(WorkflowInstance.id, WorkflowInstance.submission_id)
        .where(
            WorkflowInstance.organisation_id == organisation_id,
            or_(WorkflowInstance.submission_id.in_(submission_ids), WorkflowInstance.id.in_(_asked(submission_ids, organisation_id))),
        )
        .order_by(WorkflowInstance.id)
    )
    wanted = set(submission_ids)
    return {row.id for row in db.execute(stmt.with_for_update()) if row.submission_id in wanted}


def lock_given(
    db: Session, submission_ids: Sequence[int], organisation_id: int, *, wait: bool = True
) -> list[WorkflowInstance]:
    """The runs that another workflow gave something of these responses, locked.
    Without `wait`, only those nobody holds."""
    stmt = (
        select(WorkflowInstance)
        .where(
            WorkflowInstance.organisation_id == organisation_id,
            WorkflowInstance.id.in_(_given(submission_ids, organisation_id)),
        )
        .order_by(WorkflowInstance.id).execution_options(populate_existing=True)
    )
    return list(db.scalars(stmt.with_for_update(skip_locked=not wait)))


def is_given(db: Session, submission_ids: Sequence[int], organisation_id: int) -> bool:
    """Whether a run still has something of these responses from another workflow."""
    return bool(db.scalar(select(_given(submission_ids, organisation_id).exists())))


def fields_given(db: Session, instance_id: int, submission_ids: Sequence[int], organisation_id: int) -> set[str]:
    return set(db.scalars(select(WorkflowSource.name).where(
        WorkflowSource.organisation_id == organisation_id, WorkflowSource.instance_id == instance_id,
        WorkflowSource.submission_id.in_(submission_ids),
    )))


def forget_given(db: Session, instance_ids: Iterable[int], submission_ids: Sequence[int], organisation_id: int) -> None:
    db.execute(
        delete(WorkflowSource)
        .where(
            WorkflowSource.organisation_id == organisation_id, WorkflowSource.instance_id.in_(sorted(instance_ids)),
            WorkflowSource.submission_id.in_(submission_ids),
        )
        .execution_options(synchronize_session=False)
    )


def _about(row_ids: Sequence[int], organisation_id: int) -> Any:
    """The responses whose own runs have had to do with one of these rows."""
    return (
        select(WorkflowInstance.submission_id)
        .join(WorkflowTableRow, WorkflowTableRow.instance_id == WorkflowInstance.id)
        .where(
            WorkflowInstance.organisation_id == organisation_id, WorkflowInstance.submission_id.is_not(None),
            WorkflowTableRow.organisation_id == organisation_id, WorkflowTableRow.row_id.in_(row_ids),
        )
    )


def written_from(
    db: Session, submission_ids: Sequence[int], organisation_id: int
) -> list[tuple[int, int, bool, int, Optional[str]]]:
    """Where these responses are in tables, as (table, row, whether the step
    made the row, the run, the column or None)."""
    stmt = (
        select(WorkflowTableRow.table_id, WorkflowTableRow.row_id, WorkflowTableRow.created,
               WorkflowTableRow.instance_id, WorkflowSource.name)
        .join(WorkflowSource, WorkflowSource.table_row_id == WorkflowTableRow.id)
        .where(
            WorkflowTableRow.organisation_id == organisation_id, WorkflowSource.organisation_id == organisation_id,
            WorkflowSource.submission_id.in_(submission_ids),
        )
    )
    return [tuple(row) for row in db.execute(stmt)]


def written_by_others(
    db: Session, row_ids: Sequence[int], submission_ids: Sequence[int], organisation_id: int
) -> set[int]:
    """Those of the rows that hold something a run about another response wrote,
    also when it made that of what was there ("one more")."""
    return set(db.scalars(
        select(WorkflowTableRow.row_id)
        .join(WorkflowSource, WorkflowSource.table_row_id == WorkflowTableRow.id)
        .where(
            WorkflowTableRow.row_id.in_(row_ids), WorkflowTableRow.organisation_id == organisation_id,
            WorkflowSource.organisation_id == organisation_id, WorkflowSource.name.is_not(None),
            WorkflowSource.submission_id.not_in(submission_ids),
            # not a form step's answer, which the run about these has put there
            WorkflowSource.submission_id.in_(_about(row_ids, organisation_id)),
        )
    ))


def forget_responses(
    db: Session, submission_ids: Sequence[int], instance_ids: set[int], organisation_id: int
) -> None:
    """Nothing says any more which rows these responses, and the runs about
    them, had to do with."""
    for model, condition in (
        (WorkflowSource, WorkflowSource.submission_id.in_(submission_ids)),
        (WorkflowTableRow, WorkflowTableRow.instance_id.in_(sorted(instance_ids))),
    ):
        db.execute(
            delete(model).where(model.organisation_id == organisation_id, condition)
            .execution_options(synchronize_session=False)
        )


def submissions_in_tables(db: Session, form_id: int, organisation_id: int) -> list[int]:
    """The responses of this form that a workflow keeps something of."""
    return list(db.scalars(
        select(WorkflowSource.submission_id)
        .join(Submission, Submission.id == WorkflowSource.submission_id)
        .where(
            WorkflowSource.organisation_id == organisation_id, Submission.organisation_id == organisation_id,
            Submission.form_id == form_id,
        )
        .distinct().order_by(WorkflowSource.submission_id)
    ))
