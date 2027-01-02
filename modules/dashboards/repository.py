"""Every query is for one organisation, on top of row-level security."""

from typing import Any, Iterable, Optional

from sqlalchemy import any_, case, func, literal_column, or_, select, text, true
from sqlalchemy import delete as sql_delete
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.orm import Session
from sqlalchemy.sql import Select

from modules.forms.model import Form, FormVersion

from .model import Dashboard, DataSource, SavedQuery
from .sources import OPTION_TYPES

# --- charts ------------------------------------------------------------------------


def run_chart(db: Session, statement: Select, *, timeout_ms: int) -> list[dict[str, Any]]:
    """The statement's rows. Postgres stops it after `timeout_ms`; what the
    transaction runs next has the usual limit again."""
    db.execute(select(func.set_config("statement_timeout", str(int(timeout_ms)), True)))
    rows = [dict(row) for row in db.execute(statement).mappings().all()]
    db.execute(text("SET LOCAL statement_timeout TO DEFAULT"))
    return rows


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
    """Once a source is deleted: what was noted of it, and the queries saved
    on it. Dashboards keep their widgets, which say that it is gone. No commit."""
    for model in (DataSource, SavedQuery):
        db.execute(sql_delete(model).where(
            model.organisation_id == organisation_id, model.source_key == source_key,
        ))


# --- dashboards --------------------------------------------------------------------


def _forms_of(organisation_id: int, employee_id: int) -> Select:
    """The forms an employee who doesn't review responses can see: their own."""
    return select(Form.id).where(Form.organisation_id == organisation_id, Form.created_by == employee_id)


def list_dashboards(
    db: Session, organisation_id: int, *, employee_id: int, everything: bool, keys: Iterable[str] = (),
    is_admin: bool = False, q: Optional[str] = None, limit: int = 50, offset: int = 0,
) -> tuple[list[Dashboard], int]:
    """By name: those the employee made, or with a widget on a source they can
    see; an admin, all. `everything`: that is every form, else those they made;
    `keys`: the other sources."""
    forms = (
        or_(func.cardinality(Dashboard.form_ids) > 0, func.cardinality(Dashboard.source_keys) == 0) if everything
        else _forms_of(organisation_id, employee_id).where(Form.id == any_(Dashboard.form_ids)).exists()
    )
    seen = [Dashboard.created_by == employee_id, forms]
    if wanted := sorted(keys):
        seen.append(Dashboard.source_keys.overlap(wanted))
    where = [Dashboard.organisation_id == organisation_id]
    if not is_admin:
        where.append(or_(*seen))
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


def add(db: Session, row):
    db.add(row)
    db.flush()
    return row


def delete(db: Session, row) -> None:
    db.delete(row)
