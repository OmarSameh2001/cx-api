from typing import Optional

from sqlalchemy.orm import Session

from common import i18n
from modules.auth.dto import EmployeePrincipal

from . import service
from .dto import ImportKind, ImportResult, ImportRowError


def run(
    db: Session, *, kind: ImportKind, data: bytes, actor: EmployeePrincipal, commit: bool,
    password: Optional[str], locale: str,
) -> ImportResult:
    result, problems = service.run(db, kind=kind, data=data, actor=actor, commit=commit, password=password)
    errors = [
        ImportRowError(
            row=p.row, column=p.column, code=f"imports.{p.code}",
            message=i18n.t(f"imports.{p.code}", locale, **p.params),
        )
        for p in problems
    ]
    return result.model_copy(update={"errors": errors})


def template(kind: ImportKind, locale: str) -> bytes:
    # an empty sheet with help: reading the resource is enough
    return service.template(kind, locale)
