"""A dry run of a form's logic (T2.10.26): answers in; the path, the
questions shown, the score and the ending out, as a submit would work them
out, and what a submit would refuse. Nothing is saved, no event is emitted
and nothing is logged, so the builder (and later the workflow simulator) can
try a form as often as it likes.

It runs the same functions a submit runs (path_of, _prune_to_path,
validate_answer_values, check_lookup_answers, grade_path, pick_ending), so
it can't drift from real responses. Only those who may see the form's
answer key may run it: its scores would otherwise give the key away.
"""

from typing import Any, Optional

from sqlalchemy.orm import Session

from common import i18n
from common.errors import AppError
from modules.auth.dto import EmployeePrincipal

from . import access, behaviour, logic
from .dto import DISPLAY_TYPES, DryRunProblem, DryRunQuestion, DryRunRead, DryRunRequest


def _problem(exc: Exception, locale: str, field=None) -> DryRunProblem:
    code = getattr(exc, "code", None) or "validation.invalid_request"
    params = getattr(exc, "params", None) or {}
    try:
        detail = i18n.t(code, locale, **params)
    except Exception:  # an unknown code: its English text
        detail = str(getattr(exc, "detail", exc))
    return DryRunProblem(
        field_id=getattr(field, "id", None), key=getattr(field, "key", None), code=code, detail=detail,
    )


def _by_id(form, answers: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Answers keyed by question id; keys that name no question come back apart."""
    ids = {str(f.id) for f in form.fields}
    keys = {f.key: str(f.id) for f in form.fields if f.key}
    out: dict[str, Any] = {}
    unknown: list[str] = []
    for name, value in answers.items():
        if name in ids:
            out[name] = value
        elif name in keys:
            out[keys[name]] = value
        else:
            unknown.append(name)
    return out, unknown


def dry_run(
    db: Session, form_id: int, payload: DryRunRequest, employee: EmployeePrincipal, *, locale: str = "en",
) -> DryRunRead:
    from modules.submissions import service as submissions
    from modules.submissions.answer_rules import validate_answer_values

    from . import service as forms

    form = forms.get_form_for_employee(db, form_id, employee)
    if not access.can_see_answers(employee, form):
        raise AppError(403, "forms.dry_run_denied")
    if payload.version == "draft":
        view, number = form, None
    else:
        view = forms.published(form)
        if view is None:
            raise AppError(409, "forms.dry_run_unpublished")
        number = form.current_version.number

    answers, unknown = _by_id(view, payload.answers)
    hidden = {str(k): v for k, v in payload.hidden.items()} or None
    # the builder says which unit and role to try as; a real response takes
    # them from its respondent's token (submissions.respondent_snapshot)
    respondent = payload.respondent.model_dump(exclude_none=True) or None
    path = submissions.path_of(view, answers, hidden, respondent)
    kept = submissions._prune_to_path(view, answers, path)

    fields = {str(f.id): f for f in view.fields}
    problems: list[DryRunProblem] = []
    for fid, value in kept.items():
        try:
            validate_answer_values(view, {fid: value})
            submissions.check_lookup_answers(db, view, {fid: value})
        except AppError as exc:
            problems.append(_problem(exc, locale, fields.get(fid)))
        except Exception as exc:  # a CodedHTTPException from an older check
            if getattr(exc, "code", None) is None:
                raise
            problems.append(_problem(exc, locale, fields.get(fid)))
    not_shown = logic.not_shown_ids(view, path)
    for f in view.fields:
        if str(f.id) not in not_shown and submissions._required_missing(f, kept, path):
            problems.append(_problem(AppError(422, "submissions.field_required", question=f.question), locale, f))

    # graded on the answers that pass; one that a submit refuses counts for nothing
    refused = {str(p.field_id) for p in problems if p.field_id is not None}
    grade = submissions.grade_path(view, {k: v for k, v in kept.items() if k not in refused}, path)
    score: Optional[dict[str, Any]] = grade.as_json(view) if grade.scored else None
    ending = behaviour.pick_ending(
        view, score=grade.total if grade.scored else None, last_section_id=path.last_section_id,
    )

    shown = [
        DryRunQuestion(field_id=f.id, key=f.key, question=f.question, type=f.type, section_id=f.section_id)
        for f in sorted(view.fields, key=lambda f: (f.order or 0, f.id))
        if path.is_shown(f) and f.type not in DISPLAY_TYPES
    ]
    skipped = [f.key or str(f.id) for f in view.fields if not path.is_shown(f) and f.type not in DISPLAY_TYPES]
    return DryRunRead(
        version=number,
        sections=path.sections,
        shown=shown,
        skipped=skipped,
        answers=kept,
        unknown=unknown,
        problems=problems,
        score=score,
        ending=ending.model_dump() if ending is not None else None,
    )
