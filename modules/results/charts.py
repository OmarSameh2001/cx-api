"""Which charts a form's results show for each question, and which sections
are left out (T4.8.1, T4.8.2).

The choices are kept on the form by question key and section id, not in a
version: a new version, and a copy of the form, show what was chosen before.
One that was never touched shows its usual charts. The form's ready-made
dashboard follows the same choices (dashboards.ready_made).

They hide nothing from anybody: whoever sees the results may ask for every
question's numbers, as before.
"""

from typing import Any, Iterable, Optional

from fastapi import status
from sqlalchemy.orm import Session

from common.errors import AppError
from common.fingerprint import fingerprint, wanted_by
from modules.audit import service as audit
from modules.auth.dto import EmployeePrincipal
from modules.forms import access as form_access
from modules.forms import logic
from modules.forms import repository as forms_repository
from modules.forms.dto import DISPLAY_TYPES, GRID_TYPES, read_config

from . import service
from .dto import MOST_QUESTIONS, ChartChoices, ChartChoicesRead, ChartKind, ChartSection, QuestionCharts

_ONE_CHOICE = {"single_choice", "dropdown", "image_choice", "lookup", "boolean"}


def kinds_of(field) -> tuple[list[ChartKind], list[ChartKind]]:
    """What a question's answers can be shown as, and what they are unless
    somebody chose. None: nothing is drawn of this type."""
    kind, config = field.type, read_config(field.type, field.config)
    typed: list[ChartKind] = ["answers"] if getattr(config, "allow_other", False) else []
    if kind == "nps":
        return ["nps", "bar", "pie", "table"], ["nps", "bar"]
    if kind in ("scale", "rating"):
        return ["average", "bar", "pie", "table"], ["average", "bar"]
    if kind in service.NUMBER_TYPES:
        return ["average"], ["average"]
    if kind == "multi_choice" or (kind == "image_choice" and getattr(config, "multiple", False)):
        # a response counts under each of its answers: they are no parts of a whole
        return ["bar", "table", *typed], ["bar", *typed]
    if kind in _ONE_CHOICE:
        return ["bar", "pie", "table", *typed], ["bar", *typed]
    if kind in GRID_TYPES or kind == "ranking":
        return ["table"], ["table"]
    if kind in ("text", "long_text"):
        return ["answers"], ["answers"]
    return [], []


def _view(form) -> Any:
    from modules.forms.service import published

    return published(form) or form


def _questions(view) -> list[Any]:
    return [f for f in logic.ordered_fields(view) if f.type not in DISPLAY_TYPES]


def _key(field) -> str:
    return field.key or str(field.id)


def _stored(form) -> ChartChoices:
    return ChartChoices.model_validate(form.chart_choices or {})


def _chosen(field, stored: ChartChoices) -> Optional[list[ChartKind]]:
    """None: nobody chose. A kind the question can't have any more (its type
    changed in a new version) is left out; with none left, it has its usual ones."""
    wanted = stored.questions.get(_key(field))
    if not wanted:
        return wanted
    return [k for k in wanted if k in kinds_of(field)[0]] or None


def chosen_for(form) -> dict[str, list[ChartKind]]:
    """By question key, the charts of those somebody chose for; none of a
    question, or of its section, is an empty list. For the ready-made dashboard."""
    stored = _stored(form)
    out: dict[str, list[ChartKind]] = {}
    for field in _questions(_view(form)):
        if field.section_id is not None and field.section_id in stored.hidden_sections:
            out[_key(field)] = []
        elif (chosen := _chosen(field, stored)) is not None:
            out[_key(field)] = chosen
    return out


def _etag(stored: ChartChoices) -> str:
    return fingerprint(stored.model_dump())


def _read(form, employee: EmployeePrincipal) -> ChartChoicesRead:
    view, stored = _view(form), _stored(form)
    questions = []
    for field in _questions(view):
        kinds, usual = kinds_of(field)
        chosen = _chosen(field, stored)
        questions.append(QuestionCharts(
            key=_key(field), section_id=field.section_id, kinds=kinds, usual=usual,
            charts=usual if chosen is None else chosen,
        ))
    return ChartChoicesRead(
        form_id=form.id, questions=questions,
        sections=[
            ChartSection(id=s["id"], title=s.get("title") or "", hidden=s["id"] in stored.hidden_sections)
            for s in view.sections or []
        ],
        can_edit=form_access.can_manage_form(employee, form), etag=_etag(stored),
    )


def read(db: Session, form_id: int, employee: EmployeePrincipal) -> ChartChoicesRead:
    """For whoever may see the form's results."""
    form, _, _ = service.scope_of(db, employee=employee, form_id=form_id)
    return _read(form, employee)


def _unknown(name: str, sent: Iterable[Any], known: Iterable[Any]) -> None:
    if set(sent) - set(known):
        raise AppError(422, "results.charts_unknown", path=name)


def update(
    db: Session, form_id: int, payload: ChartChoices, employee: EmployeePrincipal, *, if_match: Optional[str]
) -> ChartChoicesRead:
    """By who may see the results and manage the form."""
    form, _, _ = service.scope_of(db, employee=employee, form_id=form_id)
    if not form_access.can_manage_form(employee, form):
        raise AppError(403, "results.charts_denied")
    forms_repository.lock_form(db, form.id)
    db.refresh(form)
    before = _stored(form)
    wanted = wanted_by(if_match)
    if wanted is None:
        raise AppError(status.HTTP_428_PRECONDITION_REQUIRED, "results.charts_if_match")
    if wanted != _etag(before):
        raise AppError(409, "results.charts_changed")

    view = _view(form)
    fields = {_key(f): f for f in _questions(view)}
    sections = {s["id"] for s in view.sections or []}
    _unknown("questions", payload.questions, fields)
    _unknown("hidden_sections", payload.hidden_sections, sections)
    for key, charts in payload.questions.items():
        _unknown(f"questions.{key}", charts, kinds_of(fields[key])[0])
    # what was chosen for a question this version doesn't ask stays: a later one may ask it again
    kept = {k: v for k, v in before.questions.items() if k not in fields}
    after = ChartChoices(
        questions={**dict(list(kept.items())[:max(0, MOST_QUESTIONS - len(payload.questions))]), **payload.questions},
        hidden_sections=sorted({*(s for s in before.hidden_sections if s not in sections), *payload.hidden_sections}),
    )
    if after != before:
        form.chart_choices = after.model_dump()
        audit.record(db, "form.charts_chosen", entity=form, data={
            "title": form.name, "questions": len(after.questions), "hidden_sections": len(after.hidden_sections),
        })
    saved = _read(form, employee)
    db.commit()
    return saved
