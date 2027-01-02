"""Excel imports of employees, units and customers (T2.5.5, T2.5.6).

One sheet, the template's header in row 1, one record per row after it.
Every row is checked first, against the organisation's data and the rest of
the file, and every problem is reported with its row and column. Only a
file without problems is saved, all of it in one transaction (all rows or
none), and only when the caller asks (commit): the same call without commit
is the preview.

Rows match existing records (upsert): employees and customers by email,
units by external id. A unit without one is matched by its name when exactly
one unit has that name and no external id, which then gets it. Empty cells
leave a matched record's value as it is.

Employees follow the same rules as the employees screen: the importer's own
units only, the admin role and admin accounts for the admin only, no role
or account holding a permission the importer doesn't (unless they're the
admin), and no one changes their own role. Units an importer who isn't the
admin moves (a new parent) must be theirs, and so must the new parent. New accounts get the password typed in the import
dialog, or one nobody knows (they sign in with Google or Microsoft). The
sheet never holds passwords.
"""
import io
import zipfile
import secrets
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable, Optional, Sequence

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.errors import AppError
from db import system_session
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.auth.service import hash_password
from modules.customers.model import Customer
from modules.employees.model import Employee
from modules.roles.service import holds_all, permission_keys
from modules.units.dto import UNIT_TYPES
from modules.units.model import Unit

from . import repository
from .dto import MAX_FILE_BYTES, MAX_ROWS, ImportKind, ImportResult

MIN_PASSWORD_LENGTH = 6
MAX_UNPACKED_BYTES = 40 * 1024 * 1024
# more than any file may have
MAX_COLUMNS_READ = 200
MAX_LINES_READ = 100_000


@dataclass(frozen=True)
class Column:
    key: str
    required: bool = False
    max_length: Optional[int] = None
    kind: str = "text"  # text, email, bool
    # turns the cell's text into the value, or raises BadCell. For columns an
    # organisation defines itself (modules/data_tables)
    parse: Optional[Callable[[str], Any]] = None


class BadCell(ValueError):
    """What a column's own `parse` found wrong, as a Problem's code and params."""

    def __init__(self, code: str, **params: Any):
        super().__init__(code)
        self.code = code
        self.params = params


COLUMNS: dict[str, list[Column]] = {
    "employees": [
        Column("email", True, 255, "email"),
        Column("first_name", True, 120),
        Column("last_name", True, 120),
        Column("username", max_length=120),
        Column("external_id", max_length=64),
        Column("phone", max_length=32),
        # the unit's external id or name; needed for a new employee
        Column("unit", max_length=255),
        Column("role", max_length=255),
        Column("manager_email", max_length=255, kind="email"),
        Column("active", kind="bool"),
    ],
    "units": [
        Column("external_id", True, 64),
        Column("name", True, 255),
        Column("type", max_length=64),
        # the parent's external id (in the file or not) or name
        Column("parent", max_length=255),
        Column("head_email", max_length=255, kind="email"),
        Column("contact_info", max_length=1000),
        Column("active", kind="bool"),
    ],
    "customers": [
        Column("email", True, 255, "email"),
        Column("first_name", True, 120),
        Column("last_name", True, 120),
        Column("phone", max_length=32),
        Column("external_id", max_length=64),
    ],
}

# who may import what: rows add records and change existing ones
NEEDED = {
    "employees": ("employees:create", "employees:update"),
    "units": ("units:create", "units:update"),
    "customers": ("customers:create", "customers:update"),
}

_EMAIL = TypeAdapter(EmailStr)
_TRUE = {"yes", "y", "true", "1", "نعم"}
_FALSE = {"no", "n", "false", "0", "لا"}


@dataclass
class Problem:
    row: Optional[int]
    column: Optional[str]
    code: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class Row:
    number: int
    values: dict[str, Any]


@dataclass
class Plan:
    rows: int = 0
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    problems: list[Problem] = field(default_factory=list)
    # run in order on commit
    steps: list[Any] = field(default_factory=list)


def ensure_allowed(kind: str, actor: EmployeePrincipal) -> None:
    if actor.is_admin:
        return
    missing = [p for p in NEEDED[kind] if p not in (actor.permissions or [])]
    if missing:
        raise AppError(403, "auth.permissions_missing", missing=", ".join(missing))


# --- reading the workbook ------------------------------------------------------------


def _cell(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, (datetime, date)):
        value = value.isoformat()
    text = str(value).strip()
    return text or None


def _header_key(value: Any) -> Optional[str]:
    text = _cell(value)
    return text.lower().replace(" ", "_").replace("-", "_") if text else None


def read_rows(kind: str, data: bytes) -> tuple[list[Row], list[Problem]]:
    return read_columns(COLUMNS[kind], data)


def ensure_unpacks_small(data: bytes) -> None:
    """A workbook is a zip: a small one can hold far more than memory does.
    Reading a part stops at the size it says here."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as parts:
            size = sum(part.file_size for part in parts.infolist())
    except (zipfile.BadZipFile, ValueError, OSError):
        return  # not a workbook, as whoever opens it will say
    if size > MAX_UNPACKED_BYTES:
        raise AppError(413, "imports.unpacks_too_large", max_mb=MAX_UNPACKED_BYTES // (1024 * 1024))


def read_columns(
    wanted: Sequence[Column], data: bytes, *, header_key: Callable[[Any], Optional[str]] = _header_key,
    max_rows: Optional[int] = None, max_cells: Optional[int] = None, max_characters: Optional[int] = None,
) -> tuple[list[Row], list[Problem]]:
    """The data rows with their cells checked one by one (required, length,
    email, yes/no), and the problems found. Raises when the file can't be read."""
    from openpyxl import load_workbook

    if len(data) > MAX_FILE_BYTES:
        raise AppError(413, "imports.too_large", max_mb=MAX_FILE_BYTES // (1024 * 1024))
    ensure_unpacks_small(data)
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:  # openpyxl raises many kinds for a file that isn't a workbook
        raise AppError(422, "imports.not_a_workbook") from None
    try:
        sheet = workbook["data"] if "data" in workbook.sheetnames else workbook.worksheets[0]
        # else one cell far to the right makes a row of 16,384
        lines = sheet.iter_rows(values_only=True, max_col=MAX_COLUMNS_READ)
        header = next(lines, None)
        columns = {c.key: c for c in wanted}
        problems: list[Problem] = []
        keys = [header_key(v) for v in (header or ())]
        for key in keys:
            if key is not None and key not in columns:
                problems.append(Problem(1, key, "unknown_column", {"column": key}))
        for column in wanted:
            if column.required and column.key not in keys:
                problems.append(Problem(1, column.key, "missing_column", {"column": column.key}))
        if problems:
            return [], problems

        rows: list[Row] = []
        seen = characters = 0
        for number, line in enumerate(lines, start=2):
            if number > MAX_LINES_READ:  # empty ones cost time too
                raise AppError(422, "imports.too_much")
            if all(v is None for v in line):
                continue
            cells = {k: _cell(v) for k, v in zip(keys, line) if k is not None}
            if not any(cells.values()):
                continue
            if len(rows) >= (max_rows or MAX_ROWS):
                raise AppError(422, "imports.too_many_rows", max=max_rows or MAX_ROWS)
            values: dict[str, Any] = {}
            for key, column in columns.items():
                value = cells.get(key)
                if value is None:
                    if column.required:
                        problems.append(Problem(number, key, "required", {"column": key}))
                    continue
                seen, characters = seen + 1, characters + len(value)
                if (max_cells and seen > max_cells) or (max_characters and characters > max_characters):
                    raise AppError(422, "imports.too_much")
                if column.max_length and len(value) > column.max_length:
                    problems.append(Problem(number, key, "too_long", {"column": key, "max": column.max_length}))
                    continue
                if column.kind == "email":
                    try:
                        value = str(_EMAIL.validate_python(value)).lower()
                    except ValidationError:
                        problems.append(Problem(number, key, "invalid_email", {"value": value}))
                        continue
                elif column.kind == "bool":
                    lowered = value.lower()
                    if lowered not in _TRUE | _FALSE:
                        problems.append(Problem(number, key, "invalid_yes_no", {"value": value}))
                        continue
                    value = lowered in _TRUE
                elif column.parse is not None:
                    try:
                        value = column.parse(value)
                    except BadCell as exc:
                        problems.append(Problem(number, key, exc.code, exc.params))
                        continue
                values[key] = value
            rows.append(Row(number, values))
        if not rows:
            problems.append(Problem(None, None, "empty"))
        return rows, problems
    finally:
        workbook.close()


def _duplicates(rows: list[Row], key: str, plan: Plan, *, fold: bool = False) -> None:
    seen: dict[str, int] = {}
    for row in rows:
        value = row.values.get(key)
        if value is None:
            continue
        value = value.lower() if fold else value
        if value in seen:
            plan.problems.append(Problem(row.number, key, "duplicate_in_file", {"column": key, "row": seen[value]}))
        else:
            seen[value] = row.number


def _changes(record, data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if getattr(record, k) != v}


def _loops(parents: dict[Any, Any], starts: list[tuple[int, Any]], code: str, column: str, plan: Plan) -> None:
    """Report rows whose new parent chain comes back to themselves."""
    for number, node in starts:
        seen = {node}
        current = parents.get(node)
        while current is not None:
            if current in seen:
                plan.problems.append(Problem(number, column, code))
                break
            seen.add(current)
            current = parents.get(current)


class _UnitFinder:
    """Units by external id or, failing that, by name (only when one unit has it)."""

    def __init__(self, units: list[Unit]):
        self.by_external = {u.external_id: u for u in units if u.external_id}
        self.by_name: dict[str, list[Unit]] = {}
        for u in units:
            self.by_name.setdefault(u.name.strip().lower(), []).append(u)

    def find(self, value: str) -> tuple[Optional[Unit], Optional[str]]:
        if value in self.by_external:
            return self.by_external[value], None
        named = self.by_name.get(value.strip().lower(), [])
        if len(named) == 1:
            return named[0], None
        return None, ("unit_ambiguous" if named else "unit_not_found")


# --- employees -------------------------------------------------------------------------


def _used_elsewhere(org: int, emails: list[str], usernames: list[str]) -> tuple[set[str], set[str]]:
    """Which of these emails and usernames another organisation's employees
    have: both are unique across organisations. Only the file's own values
    come back, never whose they are."""
    with system_session() as db:
        by_email = repository.employees_by_emails(db, emails)
        by_username = repository.employees_by_usernames(db, usernames)
        return (
            {value for value, e in by_email.items() if e.organisation_id != org},
            {value for value, e in by_username.items() if e.organisation_id != org},
        )


def _plan_employees(db: Session, rows: list[Row], actor: EmployeePrincipal, password: Optional[str]) -> Plan:
    org = actor.organisation_id
    plan = Plan(rows=len(rows))
    _duplicates(rows, "email", plan, fold=True)
    _duplicates(rows, "username", plan)
    _duplicates(rows, "external_id", plan)

    emails = [r.values["email"] for r in rows if "email" in r.values]
    managers = [r.values["manager_email"] for r in rows if "manager_email" in r.values]
    by_email = repository.employees_by_emails(db, emails + managers)
    finder = _UnitFinder(repository.units(db, org))
    roles = repository.roles_by_name(db, org)
    wanted_usernames = [u for r in rows if (u := r.values.get("username") or r.values.get("email"))]
    by_username = repository.employees_by_usernames(db, wanted_usernames)
    emails_elsewhere, usernames_elsewhere = _used_elsewhere(org, emails, wanted_usernames)
    by_external = repository.employees_by_external_ids(
        db, org, [r.values["external_id"] for r in rows if "external_id" in r.values]
    )
    in_file = {r.values["email"]: r for r in rows if "email" in r.values}
    assigned = set(actor.assigned_unit_ids or [])
    is_admin = actor.is_admin or actor.is_platform_admin

    # who manages whom once the file is in: existing ids, ("row", n) for new rows
    managed_by: dict[Any, Any] = dict(repository.manager_ids(db, org))
    loop_checks: list[tuple[int, Any]] = []
    prepared = []
    for row in rows:
        v = row.values
        if "email" not in v:
            continue
        before = len(plan.problems)
        existing = by_email.get(v["email"])
        if v["email"] in emails_elsewhere or (existing is not None and existing.organisation_id != org):
            plan.problems.append(Problem(row.number, "email", "email_in_use"))
            continue
        node = existing.id if existing is not None else ("row", row.number)
        data: dict[str, Any] = {}
        for key in ("first_name", "last_name", "phone", "external_id"):
            if key in v:
                data[key] = v[key]
        if "active" in v:
            data["is_active"] = v["active"]
        data["email"] = v["email"]

        if existing is not None and existing.unit_id not in assigned:
            plan.problems.append(Problem(row.number, "email", "employee_not_in_your_units"))
        if existing is not None and not is_admin and existing.role is not None:
            if existing.role.is_system:
                plan.problems.append(Problem(row.number, "email", "admin_admin_only"))
            elif not holds_all(actor, permission_keys(existing.role)):
                # their role holds what the importer doesn't: as on the employees screen
                plan.problems.append(Problem(row.number, "email", "stronger_account"))

        if "unit" in v:
            unit, missing = finder.find(v["unit"])
            if unit is None:
                plan.problems.append(Problem(row.number, "unit", missing, {"value": v["unit"]}))
            elif unit.id not in assigned:
                plan.problems.append(Problem(row.number, "unit", "unit_not_assigned", {"value": v["unit"]}))
            else:
                data["unit_id"] = unit.id
        elif existing is None:
            plan.problems.append(Problem(row.number, "unit", "required", {"column": "unit"}))

        if "role" in v:
            role = roles.get(v["role"].strip().lower())
            if role is None:
                plan.problems.append(Problem(row.number, "role", "role_not_found", {"value": v["role"]}))
            else:
                if role.is_system and not is_admin:
                    plan.problems.append(Problem(row.number, "role", "admin_role_admin_only"))
                elif not holds_all(actor, permission_keys(role)):
                    plan.problems.append(Problem(row.number, "role", "role_stronger", {"value": v["role"]}))
                if existing is not None and existing.id == actor.id and existing.role_id != role.id:
                    plan.problems.append(Problem(row.number, "role", "own_role"))
                data["role_id"] = role.id

        username = v.get("username") or (None if existing is not None else v["email"])
        if username is not None:
            taken = by_username.get(username)
            if username in usernames_elsewhere or (
                taken is not None and (existing is None or taken.id != existing.id)
            ):
                plan.problems.append(Problem(row.number, "username", "username_in_use", {"value": username}))
            data["username"] = username

        if "external_id" in v:
            taken = by_external.get(v["external_id"])
            if taken is not None and (existing is None or taken.id != existing.id):
                plan.problems.append(Problem(row.number, "external_id", "external_id_in_use", {"value": v["external_id"]}))

        manager_ref = None
        if "manager_email" in v:
            target = v["manager_email"]
            if target == v["email"]:
                plan.problems.append(Problem(row.number, "manager_email", "own_manager"))
            elif target in in_file:
                manager_ref = ("email", target)
            else:
                manager = by_email.get(target)
                if manager is None or manager.organisation_id != org:
                    plan.problems.append(Problem(row.number, "manager_email", "manager_not_found", {"value": target}))
                else:
                    manager_ref = ("id", manager.id)

        if len(plan.problems) == before:
            prepared.append((row, existing, node, data, manager_ref))

    # file rows a manager_email points at, as loop-check nodes
    node_of_email = {}
    for row, existing, node, _, _ in prepared:
        node_of_email[row.values["email"]] = node
    for row, existing, node, data, manager_ref in prepared:
        if manager_ref is None:
            continue
        kind, ref = manager_ref
        target = node_of_email.get(ref) if kind == "email" else ref
        if target is None:  # a file row that had problems of its own
            continue
        managed_by[node] = target
        loop_checks.append((row.number, node))
    _loops(managed_by, loop_checks, "manager_loop", "manager_email", plan)
    if plan.problems:
        return plan

    password_hash = hash_password(password) if password else None
    created: dict[str, Employee] = {}

    def create(row, data):
        def step():
            employee = Employee(
                organisation_id=org,
                password=password_hash or hash_password(secrets.token_urlsafe(32)),
                is_active=data.pop("is_active", True),
                assigned_units=[],
                **data,
            )
            repository.add(db, employee)
            audit.record_created(db, employee)
            created[row.values["email"]] = employee
        return step

    def update(existing, data):
        def step():
            before = audit.snapshot(existing)
            for k, val in data.items():
                setattr(existing, k, val)
            db.flush()
            audit.record_changes(db, existing, before)
        return step

    def set_manager(row, existing, ref):
        def step():
            employee = existing if existing is not None else created[row.values["email"]]
            kind, value = ref
            manager_id = value if kind == "id" else (
                created[value].id if value in created else by_email[value].id
            )
            if employee.manager_id != manager_id:
                before = audit.snapshot(employee)
                employee.manager_id = manager_id
                db.flush()
                if existing is not None:
                    audit.record_changes(db, employee, before)
        return step

    def known_manager_id(ref) -> Optional[int]:
        """The manager's id when they exist already; None for a new file row."""
        kind, value = ref
        if kind == "id":
            return value
        match = by_email.get(value)
        return match.id if match is not None and match.organisation_id == org else None

    manager_steps = []
    for row, existing, node, data, manager_ref in prepared:
        if existing is None:
            plan.created += 1
            plan.steps.append(create(row, data))
        else:
            if data.get("email", "").lower() == existing.email.lower():
                data.pop("email")  # same address; keep how it was written
            changes = _changes(existing, data)
            manager_changes = manager_ref is not None and (
                known_manager_id(manager_ref) is None or existing.manager_id != known_manager_id(manager_ref)
            )
            if changes or manager_changes:
                plan.updated += 1
                if changes:
                    plan.steps.append(update(existing, changes))
            else:
                plan.unchanged += 1
        if manager_ref is not None:
            manager_steps.append(set_manager(row, existing, manager_ref))
    plan.steps.extend(manager_steps)
    return plan


# --- units ---------------------------------------------------------------------------------


def _plan_units(db: Session, rows: list[Row], actor: EmployeePrincipal) -> Plan:
    org = actor.organisation_id
    plan = Plan(rows=len(rows))
    _duplicates(rows, "external_id", plan)
    units = repository.units(db, org)
    finder = _UnitFinder(units)
    heads = repository.employees_by_emails(db, [r.values["head_email"] for r in rows if "head_email" in r.values])
    in_file = {r.values["external_id"]: r for r in rows if "external_id" in r.values}

    parent_of: dict[Any, Any] = {u.id: u.parent_unit_id for u in units}
    adopted: set[int] = set()
    # who isn't the admin moves only their own units, under their own units:
    # moving another unit under theirs would widen what they see
    assigned = set(actor.assigned_unit_ids or [])
    is_admin = actor.is_admin or actor.is_platform_admin
    prepared = []
    for row in rows:
        v = row.values
        if "external_id" not in v:
            continue
        before = len(plan.problems)
        existing = finder.by_external.get(v["external_id"])
        if existing is None:
            # a unit made before external ids: matched by its name, if only one has it
            named = [u for u in finder.by_name.get(v.get("name", "").strip().lower(), [])
                     if not u.external_id and u.id not in adopted]
            if len(named) == 1:
                existing = named[0]
                adopted.add(existing.id)
        node = existing.id if existing is not None else ("row", v["external_id"])
        data: dict[str, Any] = {"external_id": v["external_id"]}
        if "name" in v:
            data["name"] = v["name"]
        if "contact_info" in v:
            data["contact_info"] = v["contact_info"]
        if "active" in v:
            data["is_active"] = v["active"]
        if "type" in v:
            lowered = v["type"].strip().lower()
            if lowered not in UNIT_TYPES:
                plan.problems.append(Problem(row.number, "type", "type_unknown",
                                             {"value": v["type"], "types": ", ".join(UNIT_TYPES)}))
            else:
                data["type"] = lowered
        if "head_email" in v:
            head = heads.get(v["head_email"])
            if head is None or head.organisation_id != org:
                plan.problems.append(Problem(row.number, "head_email", "head_not_found", {"value": v["head_email"]}))
            else:
                data["head_employee_id"] = head.id

        parent_ref = None
        if "parent" in v:
            target = v["parent"]
            if target == v["external_id"]:
                plan.problems.append(Problem(row.number, "parent", "own_parent"))
            elif target in in_file:
                parent_ref = ("row", target)
            else:
                parent, missing = finder.find(target)
                if parent is None:
                    plan.problems.append(Problem(row.number, "parent", "parent_not_found", {"value": target}))
                elif existing is not None and parent.id == existing.id:
                    plan.problems.append(Problem(row.number, "parent", "own_parent"))
                else:
                    parent_ref = ("id", parent.id)
            moved = existing is not None and parent_ref is not None and (
                parent_ref[0] == "row" or parent_ref[1] != existing.parent_unit_id
            )
            if moved and not is_admin:
                if existing.id not in assigned:
                    plan.problems.append(Problem(row.number, "external_id", "unit_not_assigned",
                                                 {"value": v["external_id"]}))
                if parent_ref[0] == "id" and parent_ref[1] not in assigned:
                    plan.problems.append(Problem(row.number, "parent", "unit_not_assigned", {"value": target}))
        if len(plan.problems) == before:
            prepared.append((row, existing, node, data, parent_ref))

    node_of_external = {row.values["external_id"]: node for row, _, node, _, _ in prepared}
    loop_checks = []
    for row, existing, node, data, parent_ref in prepared:
        if parent_ref is None:
            continue
        target = node_of_external.get(parent_ref[1]) if parent_ref[0] == "row" else parent_ref[1]
        if target is None:
            continue
        parent_of[node] = target
        loop_checks.append((row.number, node))
    _loops(parent_of, loop_checks, "parent_loop", "parent", plan)
    if plan.problems:
        return plan

    created: dict[str, Unit] = {}

    def create(row, data):
        def step():
            unit = Unit(organisation_id=org, is_active=data.pop("is_active", True), **data)
            repository.add(db, unit)
            audit.record_created(db, unit)
            created[row.values["external_id"]] = unit
        return step

    def update(existing, data):
        def step():
            before = audit.snapshot(existing)
            for k, val in data.items():
                setattr(existing, k, val)
            db.flush()
            audit.record_changes(db, existing, before)
        return step

    # file rows that matched a unit already there
    matched = {row.values["external_id"]: existing for row, existing, *_ in prepared if existing is not None}

    def known_parent_id(ref) -> Optional[int]:
        """The parent's id when it exists already; None for a unit the file adds."""
        kind, value = ref
        if kind == "id":
            return value
        return matched[value].id if value in matched else None

    def set_parent(row, existing, ref):
        def step():
            unit = existing if existing is not None else created[row.values["external_id"]]
            parent_id = known_parent_id(ref)
            if parent_id is None:
                parent_id = created[ref[1]].id
            if unit.parent_unit_id != parent_id:
                before = audit.snapshot(unit)
                unit.parent_unit_id = parent_id
                db.flush()
                if existing is not None:
                    audit.record_changes(db, unit, before)
        return step

    parent_steps = []
    for row, existing, node, data, parent_ref in prepared:
        if existing is None:
            plan.created += 1
            plan.steps.append(create(row, data))
        else:
            changes = _changes(existing, data)
            parent_changes = parent_ref is not None and (
                known_parent_id(parent_ref) is None or existing.parent_unit_id != known_parent_id(parent_ref)
            )
            if changes or parent_changes:
                plan.updated += 1
                if changes:
                    plan.steps.append(update(existing, changes))
            else:
                plan.unchanged += 1
        if parent_ref is not None:
            parent_steps.append(set_parent(row, existing, parent_ref))
    plan.steps.extend(parent_steps)
    return plan


# --- customers --------------------------------------------------------------------------


def _plan_customers(db: Session, rows: list[Row], actor: EmployeePrincipal) -> Plan:
    org = actor.organisation_id
    plan = Plan(rows=len(rows))
    _duplicates(rows, "email", plan, fold=True)
    _duplicates(rows, "external_id", plan)
    by_email = repository.customers_by_emails(db, org, [r.values["email"] for r in rows if "email" in r.values])
    by_external = repository.customers_by_external_ids(
        db, org, [r.values["external_id"] for r in rows if "external_id" in r.values]
    )
    prepared = []
    for row in rows:
        v = row.values
        if "email" not in v:
            continue
        existing = by_email.get(v["email"])
        if "external_id" in v:
            taken = by_external.get(v["external_id"])
            if taken is not None and (existing is None or taken.id != existing.id):
                plan.problems.append(Problem(row.number, "external_id", "external_id_in_use", {"value": v["external_id"]}))
                continue
        data = {k: v[k] for k in ("first_name", "last_name", "phone", "external_id") if k in v}
        data["email"] = v["email"]
        prepared.append((existing, data))
    if plan.problems:
        return plan

    def create(data):
        def step():
            customer = Customer(organisation_id=org, **data)
            repository.add(db, customer)
            audit.record_created(db, customer)
        return step

    def update(existing, data):
        def step():
            before = audit.snapshot(existing)
            for k, val in data.items():
                setattr(existing, k, val)
            db.flush()
            audit.record_changes(db, existing, before)
        return step

    for existing, data in prepared:
        if existing is None:
            plan.created += 1
            plan.steps.append(create(data))
        else:
            changes = _changes(existing, data)
            if changes:
                plan.updated += 1
                plan.steps.append(update(existing, changes))
            else:
                plan.unchanged += 1
    return plan


# --- running an import ---------------------------------------------------------------------


def run(
    db: Session, *, kind: ImportKind, data: bytes, actor: EmployeePrincipal, commit: bool,
    password: Optional[str] = None,
) -> tuple[ImportResult, list[Problem]]:
    """Checks the file and, with commit and no problems, saves every row."""
    ensure_allowed(kind, actor)
    if password is not None and kind == "employees" and len(password) < MIN_PASSWORD_LENGTH:
        raise AppError(422, "imports.password_too_short", min=MIN_PASSWORD_LENGTH)
    rows, problems = read_rows(kind, data)
    result = ImportResult(kind=kind, rows=len(rows))
    if problems and not rows:
        return result, problems
    # cell problems first, then what the rows mean together
    bad_rows = {p.row for p in problems}
    usable = [r for r in rows if r.number not in bad_rows]
    if kind == "employees":
        plan = _plan_employees(db, usable, actor, password)
    elif kind == "units":
        plan = _plan_units(db, usable, actor)
    else:
        plan = _plan_customers(db, usable, actor)
    problems = sorted(problems + plan.problems, key=lambda p: (p.row or 0, p.column or ""))
    result = result.model_copy(update={"created": plan.created, "updated": plan.updated, "unchanged": plan.unchanged})
    if problems or not commit:
        return result, problems
    try:
        for step in plan.steps:
            step()
        audit.record(
            db, "import.completed", entity_type=kind.rstrip("s"),
            organisation_id=actor.organisation_id,
            data={"kind": kind, "rows": plan.rows, "created": plan.created, "updated": plan.updated},
        )
        db.commit()
    except IntegrityError:
        # someone added the same record while this file was being saved
        db.rollback()
        raise AppError(409, "imports.conflict") from None
    return result.model_copy(update={"committed": True}), []


# --- the template ----------------------------------------------------------------------------


def template(kind: ImportKind, locale: str) -> bytes:
    """An empty workbook with the header row, and a help sheet that says
    what each column takes."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    from common import i18n

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "data"
    columns = COLUMNS[kind]
    sheet.append([c.key for c in columns])
    for i, column in enumerate(columns, start=1):
        sheet.cell(row=1, column=i).font = Font(bold=True)
        sheet.column_dimensions[sheet.cell(row=1, column=i).column_letter].width = max(16, len(column.key) + 4)
    sheet.freeze_panes = "A2"

    help_sheet = workbook.create_sheet("help")
    help_sheet.append([
        i18n.t("imports.help_column", locale), i18n.t("imports.help_required", locale),
        i18n.t("imports.help_description", locale),
    ])
    for cell in help_sheet[1]:
        cell.font = Font(bold=True)
    yes, no = i18n.t("imports.yes", locale), i18n.t("imports.no", locale)
    for column in columns:
        help_sheet.append([
            column.key, yes if column.required else no,
            i18n.t(f"imports.help_{kind}_{column.key}", locale, types=", ".join(UNIT_TYPES)),
        ])
    help_sheet.column_dimensions["A"].width = 18
    help_sheet.column_dimensions["B"].width = 12
    help_sheet.column_dimensions["C"].width = 90
    out = io.BytesIO()
    workbook.save(out)
    return out.getvalue()
