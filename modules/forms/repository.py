from typing import Callable, Iterable, Optional

from sqlalchemy import Row, delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from .model import Form, FormField, FormVersion, new_field_key


def get_form(db: Session, form_id: int) -> Optional[Form]:
    stmt = (
        select(Form)
        .where(Form.id == form_id)
        .options(selectinload(Form.fields), selectinload(Form.current_version))
    )
    return db.execute(stmt).scalar_one_or_none()


def get_live_public_form(db: Session, form_id: int, organisation_id: int) -> Optional[Form]:
    """A published form with a public link, if it belongs to this
    organisation: where an ending may send respondents (T2.11.6)."""
    stmt = select(Form).where(
        Form.id == form_id,
        Form.organisation_id == organisation_id,
        Form.is_active.is_(True),
        Form.is_archived.is_(False),
        Form.public_token.is_not(None),
        Form.current_version_id.is_not(None),
    )
    return db.execute(stmt).scalar_one_or_none()


def lock_form(db: Session, form_id: int) -> None:
    """Holds the form until the transaction ends, so two saves of its draft
    take turns: the second compares its If-Match with what the first saved.
    Call it before loading the form."""
    db.execute(select(Form.id).where(Form.id == form_id).with_for_update())


def hold_forms(db: Session, form_ids: Iterable[int], organisation_id: int) -> dict[int, Row]:
    """Those among these forms that the organisation has, by id, with their type
    and settings as they are now, for behaviour.is_anonymous. None is changed
    until the transaction ends (lock_form waits); others may hold them too."""
    stmt = select(Form.id, Form.type, Form.settings).where(
        Form.id.in_(sorted(set(form_ids))), Form.organisation_id == organisation_id
    ).order_by(Form.id)
    return {row.id: row for row in db.execute(stmt.with_for_update(read=True)).all()}


def organisation_of_token(db: Session, token: str) -> Optional[int]:
    """Whose form a public link opens, and nothing else about it."""
    return db.scalar(select(Form.organisation_id).where(Form.public_token == token))


def get_form_by_token(db: Session, token: str) -> Optional[Form]:
    stmt = (
        select(Form)
        .where(Form.public_token == token)
        .options(selectinload(Form.fields), selectinload(Form.current_version))
    )
    return db.execute(stmt).scalar_one_or_none()


def _apply_filters(
    stmt,
    *,
    organisation_id,
    is_active,
    is_archived,
    submitter_type,
    created_by,
    name=None,
    form_type=None,
):
    if organisation_id is not None:
        stmt = stmt.where(Form.organisation_id == organisation_id)
    if is_active is not None:
        stmt = stmt.where(Form.is_active.is_(is_active))
    if is_archived is not None:
        stmt = stmt.where(Form.is_archived.is_(is_archived))
    if submitter_type is not None:
        stmt = stmt.where(Form.submitter_type.any(submitter_type))
    if created_by is not None:
        stmt = stmt.where(Form.created_by == created_by)
    if name is not None:
        stmt = stmt.where(Form.name.ilike(f"%{name}%"))
    if form_type is not None:
        stmt = stmt.where(Form.type == form_type)
    return stmt


def list_forms(
    db: Session,
    *,
    organisation_id: Optional[int] = None,
    is_active: Optional[bool] = None,
    is_archived: Optional[bool] = None,
    submitter_type: Optional[str] = None,
    created_by: Optional[int] = None,
    name: Optional[str] = None,
    form_type: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> list[Form]:
    stmt = _apply_filters(
        select(Form),
        organisation_id=organisation_id,
        is_active=is_active,
        is_archived=is_archived,
        submitter_type=submitter_type,
        created_by=created_by,
        name=name,
        form_type=form_type,
    )
    stmt = stmt.order_by(Form.created_at.desc()).limit(limit).offset(offset)
    return list(db.execute(stmt).scalars().all())


def count_forms(
    db: Session,
    *,
    organisation_id: Optional[int] = None,
    is_active: Optional[bool] = None,
    is_archived: Optional[bool] = None,
    submitter_type: Optional[str] = None,
    created_by: Optional[int] = None,
    name: Optional[str] = None,
    form_type: Optional[str] = None,
) -> int:
    stmt = _apply_filters(
        select(func.count()).select_from(Form),
        organisation_id=organisation_id,
        is_active=is_active,
        is_archived=is_archived,
        submitter_type=submitter_type,
        created_by=created_by,
        name=name,
        form_type=form_type,
    )
    return db.execute(stmt).scalar_one()


def list_forms_assigned(
    db: Session,
    *,
    organisation_id: int,
    submitter_type: str,
    unit_ids: list[int],
    name: Optional[str] = None,
    form_type: Optional[str] = None,
    limit: Optional[int] = 50,  # None: every matching form
    offset: int = 0,
) -> list[Form]:
    stmt = (
        select(Form)
        .where(Form.organisation_id == organisation_id)
        .where(Form.is_active.is_(True))
        .where(Form.is_archived.is_(False))
        .where(Form.submitter_type.any(submitter_type))
        .where(Form.current_version_id.is_not(None))
    )
    no_unit_restriction = (Form.assigned_to_units.is_(None)) | (func.cardinality(Form.assigned_to_units) == 0)
    if unit_ids:
        stmt = stmt.where(no_unit_restriction | Form.assigned_to_units.overlap(unit_ids))
    else:
        stmt = stmt.where(no_unit_restriction)
    if name is not None:
        stmt = stmt.where(Form.name.ilike(f"%{name}%"))
    if form_type is not None:
        stmt = stmt.where(Form.type == form_type)
    stmt = stmt.order_by(Form.created_at.desc()).limit(limit).offset(offset)
    return list(db.execute(stmt).scalars().all())


def count_forms_assigned(
    db: Session,
    *,
    organisation_id: int,
    submitter_type: str,
    unit_ids: list[int],
    name: Optional[str] = None,
    form_type: Optional[str] = None,
) -> int:
    stmt = (
        select(func.count())
        .select_from(Form)
        .where(Form.organisation_id == organisation_id)
        .where(Form.is_active.is_(True))
        .where(Form.is_archived.is_(False))
        .where(Form.submitter_type.any(submitter_type))
        .where(Form.current_version_id.is_not(None))
    )
    no_unit_restriction = (Form.assigned_to_units.is_(None)) | (func.cardinality(Form.assigned_to_units) == 0)
    if unit_ids:
        stmt = stmt.where(no_unit_restriction | Form.assigned_to_units.overlap(unit_ids))
    else:
        stmt = stmt.where(no_unit_restriction)
    if name is not None:
        stmt = stmt.where(Form.name.ilike(f"%{name}%"))
    if form_type is not None:
        stmt = stmt.where(Form.type == form_type)
    return db.execute(stmt).scalar_one()


def create_form(
    db: Session,
    *,
    data: dict,
    fields: list[dict],
    created_by: int,
    before_commit: Optional[Callable[[Form], None]] = None,
) -> Form:
    """`before_commit` runs after the flush (the form has its id) and inside
    the same transaction, e.g. to emit an outbox event."""
    form = Form(**data, created_by=created_by)
    for f in fields:
        f.pop("id", None)
        form.fields.append(_new_field(f))
    db.add(form)
    if before_commit is not None:
        db.flush()
        before_commit(form)
    db.commit()
    db.refresh(form)
    return form


def _new_field(data: dict) -> FormField:
    # the service gives each new question its key (rules name it); a row
    # without one gets a fresh key
    data = dict(data)
    key = data.pop("key", None) or new_field_key()
    return FormField(**data, key=key)


def set_public_token(db: Session, form: Form, token: Optional[str]) -> Form:
    form.public_token = token
    db.commit()
    db.refresh(form)
    return form


def update_form(
    db: Session,
    form: Form,
    *,
    data: dict,
    fields: Optional[list[dict]],
    before_commit: Optional[Callable[[Form], None]] = None,
) -> Form:
    """`before_commit` runs once the changes are applied, inside the same
    transaction (e.g. to record them in the audit log)."""
    try:
        for key, value in data.items():
            setattr(form, key, value)
        if fields is not None:
            # diff by id so existing fields (and answers keyed by their id) survive
            existing = {f.id: f for f in form.fields}
            kept: set[int] = set()
            for f in fields:
                field_id = f.pop("id", None)
                if field_id is not None and field_id in existing:
                    obj = existing[field_id]
                    if "type" in f and f["type"] != obj.type and "key" not in f:
                        # answers of another type aren't comparable across
                        # versions (the service usually picks the new key)
                        obj.key = new_field_key()
                    for key, value in f.items():
                        setattr(obj, key, value)
                    kept.add(field_id)
                else:
                    form.fields.append(_new_field(f))
            for field_id, obj in existing.items():
                if field_id not in kept:
                    form.fields.remove(obj)
        if before_commit is not None:
            before_commit(form)
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(form)
    return form


def form_has_submissions(db: Session, form_id: int) -> bool:
    """True once a response has been submitted. Drafts don't count: opening a
    form shouldn't freeze it, and a draft is checked against the current
    structure when it is submitted."""
    from modules.submissions.model import Submission

    stmt = (
        select(Submission.id)
        .where(
            Submission.form_id == form_id,
            Submission.status.in_(("submitted", "late")),
        )
        .limit(1)
    )
    return db.execute(stmt).first() is not None


def delete_form(db: Session, form: Form) -> bool:
    """Deletes the form with its unfinished submissions (drafts, expired).
    False, with nothing deleted, if a response still references it."""
    from modules.submissions.model import Submission

    try:
        db.execute(
            delete(Submission)
            .where(
                Submission.form_id == form.id,
                Submission.status.in_(("in_progress", "expired")),
            )
            .execution_options(synchronize_session=False)
        )
        db.delete(form)
        db.commit()
    except IntegrityError:
        db.rollback()
        return False
    return True


# --- versions --------------------------------------------------------------------


def add_version(db: Session, form: Form, *, snapshot: dict, published_by: Optional[int]) -> FormVersion:
    """Publishes `snapshot` as the form's next version and makes it current.
    Flushes, doesn't commit: the caller commits with its other changes."""
    last = db.execute(
        select(func.max(FormVersion.number)).where(FormVersion.form_id == form.id)
    ).scalar()
    version = FormVersion(
        form_id=form.id, number=(last or 0) + 1, snapshot=snapshot, published_by=published_by
    )
    db.add(version)
    db.flush()
    form.current_version = version
    form.current_version_id = version.id
    return version


def list_versions(db: Session, form_id: int) -> list[FormVersion]:
    stmt = select(FormVersion).where(FormVersion.form_id == form_id).order_by(FormVersion.number.desc())
    return list(db.execute(stmt).scalars().all())


def get_version(db: Session, form_id: int, number: int) -> Optional[FormVersion]:
    stmt = select(FormVersion).where(FormVersion.form_id == form_id, FormVersion.number == number)
    return db.execute(stmt).scalar_one_or_none()


def count_submissions_by_version(db: Session, form_id: int) -> dict[int, int]:
    """Finalized submissions per version id."""
    from modules.submissions.model import Submission

    stmt = (
        select(Submission.form_version_id, func.count())
        .where(Submission.form_id == form_id, Submission.status.in_(("submitted", "late")))
        .group_by(Submission.form_version_id)
    )
    return {vid: n for vid, n in db.execute(stmt).all() if vid is not None}


def published_snapshots(db: Session, form_ids: list[int], organisation_id: int) -> dict[int, Row]:
    """Those among these forms that the organisation has, published and not
    archived, by id: the `snapshot` respondents get now, and what says who may
    answer it, which is live. Reads like a Form for behaviour.is_anonymous."""
    if not form_ids:
        return {}
    stmt = (
        select(
            Form.id, Form.name, Form.type, Form.is_active, Form.submitter_type, Form.settings, FormVersion.snapshot
        )
        .join(FormVersion, FormVersion.id == Form.current_version_id)
        .where(Form.id.in_(form_ids), Form.organisation_id == organisation_id, Form.is_archived.is_(False))
    )
    return {row.id: row for row in db.execute(stmt).all()}


def described(db: Session, form_ids: Iterable[int], organisation_id: int) -> dict[int, Row]:
    """Those among these forms that the organisation has, by id: the name, and
    the type and settings, for behaviour.is_anonymous."""
    wanted = sorted(set(form_ids))
    if not wanted:
        return {}
    stmt = select(Form.id, Form.name, Form.type, Form.settings).where(
        Form.id.in_(wanted), Form.organisation_id == organisation_id
    )
    return {row.id: row for row in db.execute(stmt).all()}


def names_in_organisation(db: Session, form_ids: Iterable[int], organisation_id: int) -> dict[int, str]:
    """The names of those among these forms that the organisation has,
    published or not."""
    wanted = list(form_ids)
    if not wanted:
        return {}
    stmt = select(Form.id, Form.name).where(Form.id.in_(wanted), Form.organisation_id == organisation_id)
    return {row.id: row.name for row in db.execute(stmt).all()}


def set_version_snapshot(db: Session, version: FormVersion, snapshot: dict) -> None:
    """Replaces a published version's snapshot: only a regrade's answer-key
    fix (T2.4.7) does. No commit."""
    version.snapshot = snapshot


def restore_draft(
    db: Session, form: Form, *, sections: Optional[list[dict]], fields: list[dict],
    scoring: Optional[dict] = None,
) -> Form:
    """Makes the draft match a version's structure and scoring config.
    Questions are matched by key, so a question still in the draft keeps its
    id; one the draft lost comes back with its old key and a new id."""
    try:
        form.sections = sections
        form.scoring = scoring
        existing = {f.key: f for f in form.fields}
        kept: set[str] = set()
        for f in fields:
            data = {k: v for k, v in f.items() if k != "id"}
            obj = existing.get(data["key"])
            if obj is not None:
                for key, value in data.items():
                    setattr(obj, key, value)
            else:
                form.fields.append(FormField(**data))
            kept.add(data["key"])
        for key, obj in existing.items():
            if key not in kept:
                form.fields.remove(obj)
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(form)
    return form
