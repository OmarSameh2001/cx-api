"""Every query is for one organisation, on top of row-level security."""

from datetime import date, datetime
from typing import Any, Iterable, Optional

from sqlalchemy import and_, any_, case, cast, func, literal_column, or_, select, text, true
from sqlalchemy import delete as sql_delete
from sqlalchemy import update as sql_update
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH, insert
from sqlalchemy.orm import Session
from sqlalchemy.sql import Select

from modules.forms.model import Form, FormVersion
from modules.submissions.model import Submission
from modules.units import repository as units_repository
from modules.workflows.model import WorkflowInstance

from .model import (
    CalculatedMeasure, Dashboard, DashboardFile, DashboardLink, DashboardSchedule, DashboardShare, DashboardSnapshot,
    DataSource, SavedQuery,
)
from .sources import OPTION_TYPES

# --- charts ------------------------------------------------------------------------


def run_chart(db: Session, statement: Select, *, timeout_ms: int) -> list[dict[str, Any]]:
    """The statement's rows. Postgres stops it after `timeout_ms`; what the
    transaction runs next has the usual limit again."""
    db.execute(select(func.set_config("statement_timeout", str(int(timeout_ms)), True)))
    rows = [dict(row) for row in db.execute(statement).mappings().all()]
    db.execute(text("SET LOCAL statement_timeout TO DEFAULT"))
    return rows


def anonymous_forms(db: Session, organisation_id: int) -> list[int]:
    """The forms whose senders may not be told now (submissions.repository.
    sender_may_be_told): part of what an answer that is kept depends on."""
    flag = func.lower(Form.settings["anonymous"].as_string())
    stmt = select(Form.id).where(
        Form.organisation_id == organisation_id, Form.type == "questionnaire", flag.in_(("true", "1")),
    )
    return list(db.scalars(stmt.order_by(Form.id)))


# --- sources -----------------------------------------------------------------------


def list_forms(db: Session, organisation_id: int, *, created_by: Optional[int] = None) -> list[tuple[int, str]]:
    """(id, name) of the forms that aren't archived, by name; with
    `created_by`, only that employee's."""
    where = [Form.organisation_id == organisation_id, Form.is_archived.is_(False)]
    if created_by is not None:
        where.append(Form.created_by == created_by)
    stmt = select(Form.id, Form.name).where(*where).order_by(func.lower(Form.name), Form.id)
    return [(row.id, row.name) for row in db.execute(stmt).all()]


def forms_created_by(db: Session, form_ids: Iterable[int], organisation_id: int, employee_id: int) -> set[int]:
    """Which of these forms the employee made."""
    wanted = sorted(set(form_ids))
    if not wanted:
        return set()
    return set(db.scalars(_forms_of(organisation_id, employee_id).where(Form.id.in_(wanted))))


def offered_choices(db: Session, form_id: int, organisation_id: int) -> list[tuple[str, Any, Any]]:
    """(key, options, config) of each choice question in every version of the form."""
    fields = FormVersion.snapshot["fields"]
    question = func.jsonb_array_elements(case(
        (func.jsonb_typeof(fields) == "array", fields), else_=literal_column("'[]'::jsonb"),
    ), type_=JSONB).table_valued("value").lateral("question")
    value = question.c.value
    key = func.coalesce(value.op("->>")("key"), value.op("->>")("id"))
    stmt = (
        select(
            key.label("key"),
            value.op("->", return_type=JSONB())("options").label("options"),
            value.op("->", return_type=JSONB())("config").label("config"),
        )
        .select_from(FormVersion)
        .join(Form, Form.id == FormVersion.form_id)
        .join(question, true())
        .where(
            Form.organisation_id == organisation_id, FormVersion.form_id == form_id,
            value.op("->>")("type").in_(OPTION_TYPES),
        )
        .distinct()
    )
    return [(row.key, row.options, row.config) for row in db.execute(stmt).all()]


def save_source(db: Session, organisation_id: int, form_id: int, snapshot: dict[str, Any]) -> None:
    """Writes the form's one row, new or not. No commit."""
    stmt = insert(DataSource).values(organisation_id=organisation_id, kind="form", form_id=form_id, snapshot=snapshot)
    db.execute(stmt.on_conflict_do_update(
        index_elements=[DataSource.organisation_id, DataSource.form_id],
        set_={"snapshot": snapshot, "refreshed_at": func.now()},
    ))


def snapshot_at(db: Session, organisation_id: int, source_key: str) -> Optional[dict[str, Any]]:
    return db.scalar(select(DataSource.snapshot).where(
        DataSource.organisation_id == organisation_id, DataSource.source_key == source_key,
    ))


def save_other_source(
    db: Session, organisation_id: int, kind: str, source_key: str, snapshot: dict[str, Any]
) -> None:
    """save_source for what isn't a form."""
    stmt = insert(DataSource).values(
        organisation_id=organisation_id, kind=kind, source_key=source_key, snapshot=snapshot,
    )
    db.execute(stmt.on_conflict_do_update(
        index_elements=[DataSource.organisation_id, DataSource.source_key],
        set_={"snapshot": snapshot, "refreshed_at": func.now()},
    ))


def forget_source(db: Session, organisation_id: int, source_key: str) -> None:
    """Once a source is deleted: what was noted of it, and the queries and
    measures saved on it. Dashboards keep their widgets, which say that it is gone. No commit."""
    for model in (DataSource, SavedQuery, CalculatedMeasure):
        db.execute(sql_delete(model).where(
            model.organisation_id == organisation_id, model.source_key == source_key,
        ))


# --- dashboards --------------------------------------------------------------------


def _forms_of(organisation_id: int, employee_id: int) -> Select:
    """The forms an employee who doesn't review responses can see: their own."""
    return select(Form.id).where(Form.organisation_id == organisation_id, Form.created_by == employee_id)


def _shared_with(organisation_id: int, employee_id: int, role_id: Optional[int], unit_id: Optional[int]) -> list[Any]:
    """Shares for this person: by name, by role, or by their unit or one above it."""
    who = [DashboardShare.employee_id == employee_id]
    if role_id is not None:
        who.append(DashboardShare.role_id == role_id)
    if unit_id is not None:
        who.append(DashboardShare.unit_id.in_(units_repository.unit_and_above(unit_id, organisation_id)))
    return [DashboardShare.organisation_id == organisation_id, or_(*who)]


def shared_with(
    db: Session, dashboard_ids: Iterable[int], organisation_id: int, *, employee_id: int, role_id: Optional[int],
    unit_id: Optional[int],
) -> dict[int, bool]:
    """Those of these dashboards that are shared with this person, each with
    whether they may edit it."""
    wanted = sorted(set(dashboard_ids))
    if not wanted:
        return {}
    stmt = (
        select(DashboardShare.dashboard_id, func.bool_or(DashboardShare.can_edit).label("can_edit"))
        .where(
            DashboardShare.dashboard_id.in_(wanted), *_shared_with(organisation_id, employee_id, role_id, unit_id),
        )
        .group_by(DashboardShare.dashboard_id)
    )
    return {row.dashboard_id: row.can_edit for row in db.execute(stmt).all()}


def list_shares(db: Session, dashboard_id: int, organisation_id: int) -> list[DashboardShare]:
    return list(db.scalars(
        select(DashboardShare)
        .where(DashboardShare.dashboard_id == dashboard_id, DashboardShare.organisation_id == organisation_id)
        .order_by(DashboardShare.id)
    ))


def replace_shares(db: Session, dashboard_id: int, organisation_id: int, shares: Iterable[DashboardShare]) -> None:
    """The dashboard's row is locked by the caller. No commit."""
    db.execute(sql_delete(DashboardShare).where(
        DashboardShare.dashboard_id == dashboard_id, DashboardShare.organisation_id == organisation_id,
    ))
    db.add_all(shares)
    db.flush()


def list_dashboards(
    db: Session, organisation_id: int, *, employee_id: int, everything: bool, keys: Iterable[str] = (),
    is_admin: bool = False, role_id: Optional[int] = None, unit_id: Optional[int] = None, q: Optional[str] = None,
    limit: int = 50, offset: int = 0,
) -> tuple[list[Dashboard], int]:
    """By name: those the employee made or that are shared with them, and of
    those open to whoever sees their data, the ones with a widget on a source
    they can see; an admin, all. `everything`: that is every form, else those
    they made; `keys`: the other sources."""
    forms = (
        or_(func.cardinality(Dashboard.form_ids) > 0, func.cardinality(Dashboard.source_keys) == 0) if everything
        else _forms_of(organisation_id, employee_id).where(Form.id == any_(Dashboard.form_ids)).exists()
    )
    data = [forms]
    if wanted := sorted(keys):
        data.append(Dashboard.source_keys.overlap(wanted))
    where = [Dashboard.organisation_id == organisation_id]
    if not is_admin:
        shared = select(DashboardShare.dashboard_id).where(
            *_shared_with(organisation_id, employee_id, role_id, unit_id)
        )
        where.append(or_(
            Dashboard.created_by == employee_id, Dashboard.id.in_(shared),
            and_(Dashboard.visibility == "data", or_(*data)),
        ))
    if q:
        where.append(Dashboard.name.icontains(q, autoescape=True))
    total = db.scalar(select(func.count()).select_from(Dashboard).where(*where)) or 0
    stmt = (
        select(Dashboard).where(*where).order_by(func.lower(Dashboard.name), Dashboard.id).limit(limit).offset(offset)
    )
    return list(db.scalars(stmt)), total


def dashboards_on_form(db: Session, organisation_id: int, form_id: int) -> list[Dashboard]:
    """The dashboards with a widget on this form, by name."""
    stmt = select(Dashboard).where(Dashboard.organisation_id == organisation_id, form_id == any_(Dashboard.form_ids))
    return list(db.scalars(stmt.order_by(func.lower(Dashboard.name), Dashboard.id)))


def dashboards_on_source(db: Session, organisation_id: int, source_key: str) -> list[Dashboard]:
    """dashboards_on_form for what isn't a form."""
    stmt = select(Dashboard).where(
        Dashboard.organisation_id == organisation_id, Dashboard.source_keys.contains([source_key]),
    )
    return list(db.scalars(stmt.order_by(func.lower(Dashboard.name), Dashboard.id)))


def get_dashboard(db: Session, dashboard_id: int, organisation_id: int, *, lock: bool = False) -> Optional[Dashboard]:
    stmt = select(Dashboard).where(Dashboard.id == dashboard_id, Dashboard.organisation_id == organisation_id)
    if lock:
        stmt = stmt.with_for_update()
    return db.execute(stmt).scalar_one_or_none()


# --- saved queries -----------------------------------------------------------------


def list_queries(
    db: Session, organisation_id: int, *, employee_id: int, everything: bool, keys: Iterable[str] = (), form_id: Optional[int] = None,
    source_key: Optional[str] = None,
) -> list[SavedQuery]:
    """By name: those the employee made or on a source they can see, as in list_dashboards."""
    seen = [
        SavedQuery.created_by == employee_id,
        SavedQuery.form_id.is_not(None) if everything
        else SavedQuery.form_id.in_(_forms_of(organisation_id, employee_id)),
    ]
    if wanted := sorted(keys):
        seen.append(SavedQuery.source_key.in_(wanted))
    where = [SavedQuery.organisation_id == organisation_id, or_(*seen)]
    if form_id is not None:
        where.append(SavedQuery.form_id == form_id)
    if source_key is not None:
        where.append(SavedQuery.source_key == source_key)
    return list(db.scalars(select(SavedQuery).where(*where).order_by(func.lower(SavedQuery.name), SavedQuery.id)))


def get_query(db: Session, query_id: int, organisation_id: int) -> Optional[SavedQuery]:
    stmt = select(SavedQuery).where(SavedQuery.id == query_id, SavedQuery.organisation_id == organisation_id)
    return db.execute(stmt).scalar_one_or_none()


# --- calculated measures -----------------------------------------------------------


def _of_source(form_id: Optional[int], source_key: Optional[str]) -> Any:
    if form_id is not None:
        return CalculatedMeasure.form_id == form_id
    return CalculatedMeasure.source_key == source_key


def list_measures(
    db: Session, organisation_id: int, *, form_id: Optional[int] = None, source_key: Optional[str] = None
) -> list[CalculatedMeasure]:
    """Those of one source, by name."""
    stmt = select(CalculatedMeasure).where(
        CalculatedMeasure.organisation_id == organisation_id, _of_source(form_id, source_key),
    )
    return list(db.scalars(stmt.order_by(func.lower(CalculatedMeasure.name), CalculatedMeasure.id)))


def count_measures(
    db: Session, organisation_id: int, *, form_id: Optional[int] = None, source_key: Optional[str] = None
) -> int:
    return db.scalar(select(func.count()).select_from(CalculatedMeasure).where(
        CalculatedMeasure.organisation_id == organisation_id, _of_source(form_id, source_key),
    )) or 0


def measures_by_id(
    db: Session, organisation_id: int, ids: Iterable[int], *, form_id: Optional[int] = None,
    source_key: Optional[str] = None,
) -> dict[int, CalculatedMeasure]:
    """Those of these that are of this source."""
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    stmt = select(CalculatedMeasure).where(
        CalculatedMeasure.organisation_id == organisation_id, CalculatedMeasure.id.in_(wanted),
        _of_source(form_id, source_key),
    )
    return {row.id: row for row in db.scalars(stmt)}


def get_measure(
    db: Session, measure_id: int, organisation_id: int, *, lock: bool = False
) -> Optional[CalculatedMeasure]:
    stmt = select(CalculatedMeasure).where(
        CalculatedMeasure.id == measure_id, CalculatedMeasure.organisation_id == organisation_id,
    )
    if lock:
        stmt = stmt.with_for_update()
    return db.execute(stmt).scalar_one_or_none()


def count_measure_users(db: Session, organisation_id: int, measure_id: int) -> int:
    """How many dashboards and saved queries have a chart that uses it."""
    chart = {"query": {"measures": [{"measure_id": measure_id}]}}
    found = 0
    for model, holds in ((Dashboard, {"widgets": [{"chart": chart}]}), (SavedQuery, chart)):
        found += db.scalar(select(func.count()).select_from(model).where(
            model.organisation_id == organisation_id, model.definition.contains(holds),
        )) or 0
    return found


def add(db: Session, row):
    db.add(row)
    db.flush()
    return row


def delete(db: Session, row) -> None:
    db.delete(row)


# --- links, files, schedules and snapshots (E4.9) ------------------------------------


def _one(
    db: Session, model: Any, id_: int, organisation_id: int, *, lock: bool = False, skip_locked: bool = False
) -> Any:
    stmt = select(model).where(model.id == id_, model.organisation_id == organisation_id)
    if lock:
        stmt = stmt.with_for_update(skip_locked=skip_locked).execution_options(populate_existing=True)
    return db.execute(stmt).scalar_one_or_none()


def list_links(db: Session, dashboard_id: int, organisation_id: int, *, now: datetime) -> list[DashboardLink]:
    """Those that still work, the newest first."""
    return list(db.scalars(
        select(DashboardLink)
        .where(
            DashboardLink.dashboard_id == dashboard_id, DashboardLink.organisation_id == organisation_id,
            DashboardLink.expires_at > now,
        )
        .order_by(DashboardLink.id.desc())
    ))


def end_links(db: Session, dashboard_id: int, organisation_id: int) -> int:
    return db.execute(sql_delete(DashboardLink).where(
        DashboardLink.dashboard_id == dashboard_id, DashboardLink.organisation_id == organisation_id,
    ).execution_options(synchronize_session=False)).rowcount or 0


def get_link(db: Session, link_id: int, organisation_id: int) -> Optional[DashboardLink]:
    return _one(db, DashboardLink, link_id, organisation_id)


def get_file(db: Session, file_id: int, organisation_id: int, *, lock: bool = False) -> Optional[DashboardFile]:
    return _one(db, DashboardFile, file_id, organisation_id, lock=lock)


def count_waiting_files(db: Session, organisation_id: int, employee_id: int, *, since: datetime) -> int:
    return db.scalar(select(func.count()).select_from(DashboardFile).where(
        DashboardFile.organisation_id == organisation_id, DashboardFile.employee_id == employee_id,
        DashboardFile.status.in_(("pending", "running")), DashboardFile.created_at > since,
    )) or 0


def list_schedules(db: Session, dashboard_id: int, organisation_id: int) -> list[DashboardSchedule]:
    return list(db.scalars(
        select(DashboardSchedule)
        .where(DashboardSchedule.dashboard_id == dashboard_id, DashboardSchedule.organisation_id == organisation_id)
        .order_by(DashboardSchedule.id)
    ))


def get_schedule(
    db: Session, schedule_id: int, organisation_id: int, *, lock: bool = False, skip_locked: bool = False
) -> Optional[DashboardSchedule]:
    return _one(db, DashboardSchedule, schedule_id, organisation_id, lock=lock, skip_locked=skip_locked)


def get_snapshot(
    db: Session, snapshot_id: int, organisation_id: int, *, lock: bool = False, skip_locked: bool = False
) -> Optional[DashboardSnapshot]:
    return _one(db, DashboardSnapshot, snapshot_id, organisation_id, lock=lock, skip_locked=skip_locked)


def organisations_of(db: Session, model: Any, ids: list[int]) -> list[tuple[int, int]]:
    """(id, organisation) of these rows, in the order of `ids`. For the job,
    which goes through every organisation."""
    if not ids:
        return []
    whose = dict(db.execute(select(model.id, model.organisation_id).where(model.id.in_(ids))).tuples().all())
    return [(i, whose[i]) for i in ids if i in whose]


def forms_of_workflow(db: Session, workflow_id: int, organisation_id: int) -> set[int]:
    """The forms whose responses its runs are of."""
    stmt = (
        select(Submission.form_id)
        .join(WorkflowInstance, WorkflowInstance.submission_id == Submission.id)
        .where(
            WorkflowInstance.workflow_id == workflow_id, WorkflowInstance.organisation_id == organisation_id,
            Submission.organisation_id == organisation_id,
        )
        .distinct()
    )
    return set(db.scalars(stmt))


def forget_snapshots(db: Session, organisation_id: int, *, now: datetime, later_than: Optional[date]) -> None:
    """Deletes the organisation's snapshots and files, and has those that are
    being taken begin again. `later_than`: not the snapshots that are only of
    forms' responses from after that day. No commit."""
    # first: one that is saved while this waits for it is then among the done
    db.execute(
        sql_update(DashboardSnapshot)
        .where(DashboardSnapshot.organisation_id == organisation_id, DashboardSnapshot.status == "pending")
        .values(next_attempt_at=now, attempts=0).execution_options(synchronize_session=False)
    )
    gone = [DashboardSnapshot.organisation_id == organisation_id, DashboardSnapshot.status == "done"]
    if later_than is not None:
        # a period says nothing of the rows of a table or the runs of a workflow
        other = func.jsonb_path_exists(
            DashboardSnapshot.definition, cast('$.widgets[*].chart.query.source.type ? (@ != "form")', JSONPATH),
        )
        gone.append(or_(DashboardSnapshot.period_from.is_(None), DashboardSnapshot.period_from <= later_than, other))
    for model, where in ((DashboardSnapshot, gone), (DashboardFile, [DashboardFile.organisation_id == organisation_id])):
        db.execute(sql_delete(model).where(*where).execution_options(synchronize_session=False))


def purge(
    db: Session, *, files_before: datetime, links_before: datetime, snapshots_before: datetime
) -> dict[str, int]:
    """Over every organisation: the job's. No commit."""
    old = {
        "files": (DashboardFile, DashboardFile.created_at < files_before),
        "links": (DashboardLink, DashboardLink.expires_at < links_before),
        "snapshots": (DashboardSnapshot, DashboardSnapshot.created_at < snapshots_before),
    }
    return {
        name: db.execute(sql_delete(model).where(where).execution_options(synchronize_session=False)).rowcount or 0
        for name, (model, where) in old.items()
    }
