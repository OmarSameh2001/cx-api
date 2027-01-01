from typing import Optional

from sqlalchemy.orm import Session

from common import i18n
from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import ImportKind, ImportResult, ImportRowError


def row_errors(problems: list[service.Problem], locale: str) -> list[ImportRowError]:
    """The problems in the caller's language. A code with its own category
    (data_tables.not_number) keeps it; the others are this module's."""
    found = []
    for p in problems:
        code = p.code if "." in p.code else f"imports.{p.code}"
        found.append(ImportRowError(row=p.row, column=p.column, code=code, message=i18n.t(code, locale, **p.params)))
    return found


def run(
    db: Session, *, kind: ImportKind, data: bytes, actor: EmployeePrincipal, commit: bool,
    password: Optional[str], locale: str,
) -> ImportResult:
    result, problems = service.run(db, kind=kind, data=data, actor=actor, commit=commit, password=password)
    return result.model_copy(update={"errors": row_errors(problems, locale)})


def template(kind: ImportKind, locale: str) -> bytes:
    # an empty sheet with help: reading the resource is enough
    return service.template(kind, locale)
