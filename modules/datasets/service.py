"""Data from outside that charts can be made of (E4.6): a file, JSON behind a
URL, or a table of a database.

Who reaches one is as for data tables: datasets:update sees and changes them
all; datasets:read charts those whose `role_ids` hold the caller's role. Its
rows belong to no unit, so there is no unit to limit anyone by: whoever may
chart a dataset may see all of it.

Nothing waits for an outside server with a database connection in hand: the
pool is small, and one slow server would stop every organisation.
"""

from contextlib import contextmanager
from threading import Lock
from typing import Any, Callable, Iterator, Optional
from urllib.parse import urlsplit

from fastapi import status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.errors import AppError
from common.services import safe_http, secrets
from config import DashboardsEnv, DatasetsEnv as Env
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.files import service as files

from . import external, reader, repository
from .dto import DatabaseConnection, DatabaseCreate, DatasetList, DatasetRead, DatasetUpdate, UrlConnection, UrlCreate
from .model import Dataset

PURPOSE = "dataset"
MAX_JSON_BYTES = 5 * 1024 * 1024
DATABASES = ("postgres", "mysql")
AT_ONCE = 4
IN_ALL = 16
_turns: dict[int, int] = {}
_turns_lock = Lock()
_CONTENT_TYPES = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "csv": "text/csv",
    "json": "application/json",
}


# --- who may see one ---------------------------------------------------------------


def _manages(employee: EmployeePrincipal) -> bool:
    return "datasets:update" in employee.permissions


def _may(row: Dataset, employee: EmployeePrincipal) -> bool:
    if row.organisation_id != employee.organisation_id:
        return False
    return _manages(employee) or ("datasets:read" in employee.permissions and employee.role_id in row.role_ids)


def readable(db: Session, employee: EmployeePrincipal) -> list[Dataset]:
    if not _manages(employee) and "datasets:read" not in employee.permissions:
        return []
    return [row for row in repository.list_datasets(db, employee.organisation_id) if _may(row, employee)]


def get_readable(db: Session, dataset_id: int, employee: EmployeePrincipal) -> Dataset:
    row = repository.get(db, dataset_id, employee.organisation_id)
    if row is None or not _may(row, employee):
        raise AppError(404, "datasets.not_found")
    return row


def _locked(db: Session, dataset_id: int, employee: EmployeePrincipal) -> Dataset:
    row = repository.get(db, dataset_id, employee.organisation_id, lock=True)
    if row is None or not _may(row, employee):
        raise AppError(404, "datasets.not_found")
    return row


def _read(row: Dataset, employee: EmployeePrincipal) -> DatasetRead:
    manages = _manages(employee)
    return DatasetRead(
        id=row.id, name=row.name, kind=row.kind, columns=row.columns, row_count=row.row_count,
        drift=row.drift, refreshed_at=row.refreshed_at, role_ids=row.role_ids if manages else None,
        config=row.config if manages else None, can_edit=manages, can_delete="datasets:delete" in employee.permissions,
    )


def list_datasets(db: Session, employee: EmployeePrincipal) -> DatasetList:
    return DatasetList(items=[_read(row, employee) for row in readable(db, employee)])


def get_dataset(db: Session, dataset_id: int, employee: EmployeePrincipal) -> DatasetRead:
    return _read(get_readable(db, dataset_id, employee), employee)


# --- reading from outside ----------------------------------------------------------


def _outside(code: str) -> AppError:
    at_fault = status.HTTP_504_GATEWAY_TIMEOUT if code == "timeout" else 422
    return AppError(at_fault, f"datasets.outside_{code}")


@contextmanager
def _turn(organisation_id: int) -> Iterator[None]:
    """For all that waits for somebody else's server. It holds one of the
    threads that every request shares, so an organisation has AT_ONCE of them
    and all together IN_ALL. Refused at once when they are taken: to wait for
    one would hold a thread just the same."""
    with _turns_lock:
        if _turns.get(organisation_id, 0) >= AT_ONCE or sum(_turns.values()) >= IN_ALL:
            raise AppError(status.HTTP_503_SERVICE_UNAVAILABLE, "datasets.outside_busy")
        _turns[organisation_id] = _turns.get(organisation_id, 0) + 1
    try:
        yield
    finally:
        with _turns_lock:
            _turns[organisation_id] -= 1
            if not _turns[organisation_id]:
                del _turns[organisation_id]


def _fetch(connection: UrlConnection, organisation_id: int) -> reader.Parsed:
    try:
        with _turn(organisation_id):
            document = safe_http.get_json(connection.url, max_bytes=MAX_JSON_BYTES)
    except safe_http.UnsafeUrl as exc:
        raise _outside("unreachable" if exc.code == "unresolvable" else "unsafe") from None
    except safe_http.HttpFailure as exc:
        known = {"timeout", "too_large", "not_json"}
        raise _outside(exc.code if exc.code in known else "unreachable") from None
    return reader.read_json(document, connection.records_path)


def _inspect(target: external.Target, organisation_id: int) -> reader.Parsed:
    try:
        with _turn(organisation_id):
            seconds = DashboardsEnv.DASHBOARD_QUERY_TIMEOUT_MS / 1000
            return reader.Parsed(external.columns_of(target, seconds=seconds), [])
    except external.Failure as exc:
        raise _outside(exc.code) from None


def _target(kind: str, connection: DatabaseConnection) -> external.Target:
    return external.target_of(kind, connection.model_dump(exclude={"password"}), connection.password.get_secret_value())


def _context(row: Dataset) -> str:
    return f"dataset:{row.organisation_id}:{row.id}"


def _seal(row: Dataset, secret: str) -> None:
    try:
        row.secret_encrypted = secrets.encrypt(secret, context=_context(row))
    except secrets.SecretsUnavailable:
        raise AppError(503, "datasets.unavailable") from None


def _unseal(row: Dataset) -> str:
    try:
        return secrets.decrypt(row.secret_encrypted or "", context=_context(row))
    except (secrets.SecretsUnavailable, secrets.SecretsInvalid):
        raise AppError(503, "datasets.unavailable") from None


def target_of(row: Dataset) -> external.Target:
    """The database behind a dataset, for a chart's query."""
    return external.target_of(row.kind, row.config, _unseal(row))


def run(target: external.Target, statement: Any, organisation_id: int) -> list[dict[str, Any]]:
    try:
        with _turn(organisation_id):
            return external.run(target, statement, seconds=DashboardsEnv.DASHBOARD_QUERY_TIMEOUT_MS / 1000)
    except external.Failure as exc:
        raise _outside(exc.code) from None


def note_changed(db: Session, dataset_id: int, employee: EmployeePrincipal) -> None:
    """A chart found a column, or the table, gone, or one that was gone back:
    marks the dataset by what is there now (T4.6.7). Its columns stay as they
    are, so the database goes on being asked: a table that a nightly job makes
    anew comes back by itself. Commits. Quiet when it can't."""
    row = get_readable(db, dataset_id, employee)
    target, was, organisation_id = target_of(row), row.secret_encrypted, row.organisation_id
    db.rollback()
    try:
        with _turn(organisation_id):
            columns = external.columns_of(target, seconds=DashboardsEnv.DASHBOARD_QUERY_TIMEOUT_MS / 1000)
    except external.Failure as exc:
        if exc.code != "changed":
            return
        columns = []  # the whole table went
    except AppError:
        return
    row = _locked(db, dataset_id, employee)
    if row.secret_encrypted == was:
        row.drift = _drifted(row, columns)
    db.commit()


def _url_config(connection: UrlConnection) -> dict[str, Any]:
    return {"host": urlsplit(connection.url).hostname or "", "records_path": connection.records_path}


def _database_config(connection: DatabaseConnection) -> dict[str, Any]:
    return connection.model_dump(mode="json", exclude={"password"})


# --- changing ----------------------------------------------------------------------


def _ensure_roles(db: Session, organisation_id: int, role_ids: list[int]) -> list[int]:
    wanted = sorted(set(role_ids))
    if repository.roles_in_organisation(db, organisation_id, wanted) != set(wanted):
        raise AppError(422, "datasets.role_not_found")
    return wanted


def _ensure_name_free(db: Session, organisation_id: int, name: str, keep_id: Optional[int] = None) -> None:
    if repository.name_taken(db, organisation_id, name, keep_id):
        raise AppError(409, "datasets.name_taken")


def _drifted(row: Dataset, columns: list[dict[str, str]]) -> list[dict[str, str]]:
    """The columns there were that are gone or of another type now. One that
    came back as it was is no longer among them (T4.6.7)."""
    now = {c["key"]: c for c in columns}
    before = {d["key"]: {k: d[k] for k in ("key", "name", "type")} for d in row.drift}
    before = {**{c["key"]: c for c in row.columns}, **before}
    return [
        {**c, "problem": "type" if key in now else "missing"} for key, c in before.items()
        if key not in now or now[key]["type"] != c["type"]
    ]


def _fill(db: Session, row: Dataset, found: reader.Parsed) -> None:
    row.columns = found.columns
    if row.kind not in DATABASES:
        repository.replace_rows(db, row.id, row.organisation_id, found.rows)
        row.row_count = len(found.rows)


def _flush(db: Session) -> None:
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise AppError(409, "datasets.name_taken") from None


def _create(
    db: Session, employee: EmployeePrincipal, *, name: str, kind: str, role_ids: list[int], config: dict[str, Any],
    secret: Optional[str], read: Callable[[], reader.Parsed],
) -> Dataset:
    """No commit."""
    organisation_id = employee.organisation_id

    def check() -> list[int]:
        _ensure_name_free(db, organisation_id, name)
        if repository.count(db, organisation_id) >= Env.DATASETS_MAX_PER_ORGANISATION:
            raise AppError(409, "datasets.too_many", max=Env.DATASETS_MAX_PER_ORGANISATION)
        return _ensure_roles(db, organisation_id, role_ids)

    if secret is not None and not secrets.enabled():
        raise AppError(503, "datasets.unavailable")
    check()
    db.rollback()  # gives the connection back while the outside is read
    found = read()
    row = Dataset(
        organisation_id=organisation_id, name=name, kind=kind, role_ids=check(), config=config, columns=found.columns,
        drift=[], created_by=employee.id,
    )
    db.add(row)
    _flush(db)
    if secret is not None:
        _seal(row, secret)
    _fill(db, row, found)
    audit.record_created(db, row, data={"title": name, "kind": kind})
    return row


def _saved(db: Session, row: Dataset, employee: EmployeePrincipal) -> DatasetRead:
    db.flush()
    db.refresh(row)
    saved = _read(row, employee)
    db.commit()
    return saved


def _keep_file(db: Session, row: Dataset, name: str, data: bytes) -> None:
    """The file as it was sent, in place of the one before. Nobody owns it, so
    the files API gives it to nobody. Commits."""
    dataset_id, organisation_id = row.id, row.organisation_id
    files.delete_attached(db, attached_type=PURPOSE, attached_ids=[dataset_id])
    stored = files.put_bytes(
        db, organisation_id=organisation_id, purpose=PURPOSE, name=name,
        content_type=_CONTENT_TYPES[name.rsplit(".", 1)[-1].lower()], data=data,
    )
    files.attach(db, stored, attached_type=PURPOSE, attached_id=dataset_id)


def create_from_file(
    db: Session, employee: EmployeePrincipal, *, name: str, role_ids: list[int], file_name: str, data: bytes,
    records_path: str = "",
) -> DatasetRead:
    row = _create(
        db, employee, name=name, kind="file", role_ids=role_ids, secret=None,
        config={"file_name": files.clean_name(file_name), "records_path": records_path},
        read=lambda: reader.read_file(file_name, data, records_path),
    )
    _keep_file(db, row, file_name, data)
    return _saved(db, row, employee)


def create_from_url(db: Session, payload: UrlCreate, employee: EmployeePrincipal) -> DatasetRead:
    row = _create(
        db, employee, name=payload.name, kind="url", role_ids=payload.role_ids, config=_url_config(payload.connection),
        secret=payload.connection.url, read=lambda: _fetch(payload.connection, employee.organisation_id),
    )
    return _saved(db, row, employee)


def create_from_database(db: Session, payload: DatabaseCreate, employee: EmployeePrincipal) -> DatasetRead:
    row = _create(
        db, employee, name=payload.name, kind=payload.kind, role_ids=payload.role_ids,
        config=_database_config(payload.connection), secret=payload.connection.password.get_secret_value(),
        read=lambda: _inspect(_target(payload.kind, payload.connection), employee.organisation_id),
    )
    return _saved(db, row, employee)


def update_dataset(db: Session, dataset_id: int, payload: DatasetUpdate, employee: EmployeePrincipal) -> DatasetRead:
    row = _locked(db, dataset_id, employee)
    before = audit.snapshot(row)
    if "name" in payload.model_fields_set:
        _ensure_name_free(db, row.organisation_id, payload.name, keep_id=row.id)
        row.name = payload.name
    if "role_ids" in payload.model_fields_set:
        row.role_ids = _ensure_roles(db, row.organisation_id, payload.role_ids)
    _flush(db)
    audit.record_changes(db, row, before)
    return _saved(db, row, employee)


def _renew(
    db: Session, dataset_id: int, employee: EmployeePrincipal, found: reader.Parsed, *, kinds: tuple[str, ...],
    config: Optional[dict[str, Any]] = None, secret: Optional[str] = None, was: Optional[str] = None,
) -> Dataset:
    """What was just read in place of what there is. `was`: the sealed secret
    it was read with; another one by now means it is of another place. No commit."""
    row = _locked(db, dataset_id, employee)
    if row.kind not in kinds or (was is not None and row.secret_encrypted != was):
        raise AppError(409, "datasets.changed_meanwhile")
    row.drift = _drifted(row, found.columns)
    if config is not None:
        row.config = config
    if secret is not None:
        _seal(row, secret)
    _fill(db, row, found)
    row.refreshed_at = func.now()
    audit.record(db, "dataset.refreshed", entity=row, data={
        "title": row.name, "connection_changed": secret is not None, "columns_changed": len(row.drift),
    })
    return row


def replace_file(
    db: Session, dataset_id: int, employee: EmployeePrincipal, *, file_name: str, data: bytes
) -> DatasetRead:
    row = get_readable(db, dataset_id, employee)
    if row.kind != "file":
        raise AppError(422, "datasets.wrong_kind")
    path = row.config.get("records_path", "")
    db.rollback()
    found = reader.read_file(file_name, data, path)
    row = _renew(
        db, dataset_id, employee, found, kinds=("file",),
        config={"file_name": files.clean_name(file_name), "records_path": path},
    )
    _keep_file(db, row, file_name, data)
    return _saved(db, row, employee)


def refresh(db: Session, dataset_id: int, employee: EmployeePrincipal) -> DatasetRead:
    """Reads the URL, or the database's columns, again."""
    row = get_readable(db, dataset_id, employee)
    if row.kind == "file":
        raise AppError(422, "datasets.wrong_kind")
    kind, was, secret, config = row.kind, row.secret_encrypted, _unseal(row), dict(row.config)
    db.rollback()
    if kind == "url":
        found = _fetch(UrlConnection(url=secret, records_path=config.get("records_path", "")), employee.organisation_id)
    else:
        found = _inspect(external.target_of(kind, config, secret), employee.organisation_id)
    return _saved(db, _renew(db, dataset_id, employee, found, kinds=(kind,), was=was), employee)


def change_url(db: Session, dataset_id: int, connection: UrlConnection, employee: EmployeePrincipal) -> DatasetRead:
    get_readable(db, dataset_id, employee)
    db.rollback()
    found = _fetch(connection, employee.organisation_id)
    row = _renew(
        db, dataset_id, employee, found, kinds=("url",), config=_url_config(connection), secret=connection.url,
    )
    return _saved(db, row, employee)


def change_database(
    db: Session, dataset_id: int, connection: DatabaseConnection, employee: EmployeePrincipal
) -> DatasetRead:
    """The password is always asked for: the stored one is never sent to a
    host somebody just typed in."""
    kind = get_readable(db, dataset_id, employee).kind
    if kind not in DATABASES:
        raise AppError(422, "datasets.wrong_kind")
    db.rollback()
    found = _inspect(_target(kind, connection), employee.organisation_id)
    row = _renew(
        db, dataset_id, employee, found, kinds=(kind,), config=_database_config(connection),
        secret=connection.password.get_secret_value(),
    )
    return _saved(db, row, employee)


def delete_dataset(db: Session, dataset_id: int, employee: EmployeePrincipal) -> None:
    from modules.dashboards import repository as dashboards_repository

    row = _locked(db, dataset_id, employee)
    audit.record_deleted(db, row, data={"title": row.name, "kind": row.kind})
    files.delete_attached(db, attached_type=PURPOSE, attached_ids=[row.id])
    dashboards_repository.forget_source(db, row.organisation_id, f"dataset:{row.id}")
    db.delete(row)
    db.commit()
