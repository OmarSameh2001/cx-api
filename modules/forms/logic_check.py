"""A check of a form's logic for dead ends (T2.11.12): sections no route
reaches, routes that can never be taken, questions that are never shown and
rules that read a question that isn't there. These are warnings for the
builder: they don't stop a save. Nothing is saved, emitted or logged.

The check looks at structure only. A rule that reads no answer (a constant)
is worked out; one that reads answers is assumed to be able to hold or not,
so a section is called unreached only when no route or fall-through can lead
there, whatever the answers. It reads the same routes as respondents do
(logic.section_routes), so old branching counts.
"""

from typing import Any, Optional

from sqlalchemy.orm import Session

from common.errors import AppError
from common.services.rules import RuleError, evaluate, truthy
from modules.auth.dto import EmployeePrincipal

from . import logic
from .dto import DISPLAY_TYPES, LogicCheckRead, LogicWarning


def _constant(rule: Any) -> Optional[bool]:
    """Whether a rule that reads nothing holds; None when it reads an answer
    (or isn't a valid rule)."""
    if rule is None:
        return None
    try:
        if logic.references(rule):
            return None
        return truthy(evaluate(rule, {"q": {}, "hidden": {}, "respondent": {}}))
    except (ValueError, RuleError):
        return None


def _missing(rule: Any, keys: set[str]) -> list[str]:
    try:
        refs = logic.references(rule)
    except ValueError:
        return []
    seen: list[str] = []
    for ref in refs:
        if ref.kind == "q" and ref.name not in keys and ref.name not in seen:
            seen.append(ref.name)
    return seen


def check_form(form: Any) -> list[LogicWarning]:
    fields = list(form.fields)
    sections = logic.ordered_sections(form.sections or [])
    keys = {f.key for f in fields if f.key and f.type not in DISPLAY_TYPES}
    out: list[LogicWarning] = []

    for f in sorted(fields, key=lambda f: (f.order or 0, f.id or 0)):
        for rule in (getattr(f, "visible_if", None), logic.required_rule(f)):
            for key in _missing(rule, keys) if rule is not None else []:
                out.append(LogicWarning(code="rule_reads_missing", field_id=f.id, key=key))
        if _constant(getattr(f, "visible_if", None)) is False:
            out.append(LogicWarning(code="question_never_shown", field_id=f.id))

    if not sections:
        return out

    position = {s["id"]: i for i, s in enumerate(sections)}
    edges: dict[int, set[int]] = {i: set() for i in range(len(sections))}
    for i, section in enumerate(sections):
        always = False
        for route in logic.section_routes(section, fields):
            if not isinstance(route, dict):
                continue
            when = route.get("when")
            for key in _missing(when, keys):
                out.append(LogicWarning(code="rule_reads_missing", section_id=section["id"], key=key))
            if always:
                out.append(LogicWarning(code="route_shadowed", section_id=section["id"]))
                continue
            holds = _constant(when)
            if holds is False:
                out.append(LogicWarning(code="route_never_holds", section_id=section["id"]))
                continue
            target = route.get("to")
            if isinstance(target, int) and not isinstance(target, bool) and position.get(target, -1) > i:
                edges[i].add(position[target])
            if holds:
                always = True
        if not always:
            target = section.get("next_section_id")
            if target == "end":
                continue
            if isinstance(target, int) and not isinstance(target, bool) and position.get(target, -1) > i:
                edges[i].add(position[target])
            elif i + 1 < len(sections):
                edges[i].add(i + 1)

    reached = {0}
    stack = [0]
    while stack:
        for nxt in edges[stack.pop()]:
            if nxt not in reached:
                reached.add(nxt)
                stack.append(nxt)
    in_section = {f.section_id for f in fields}
    for i, section in enumerate(sections):
        if i not in reached:
            out.append(LogicWarning(code="unreached_section", section_id=section["id"]))
        if section["id"] not in in_section:
            out.append(LogicWarning(code="section_empty", section_id=section["id"]))
    return out


def logic_check(
    db: Session, form_id: int, employee: EmployeePrincipal, *, version: str = "draft",
) -> LogicCheckRead:
    from . import service as forms

    # the same organisation-scoped load as every form read: another
    # organisation's form is a 404
    form = forms.get_form_for_employee(db, form_id, employee)
    if version == "draft":
        view = form
    else:
        view = forms.published(form)
        if view is None:
            raise AppError(409, "forms.dry_run_unpublished")
    return LogicCheckRead(warnings=check_form(view))
