"""What a workflow's rules read (E3.3): the data they run on, and which `var`
paths may be written in them.

  q.<key>, q.<key>.<row>      answers, by field key, as the form's own rules
                              see them (forms.logic.answer_value)
  hidden.<name>               values from the signed prefilled link
  submission.id|score|status|attempt_number
                              the score is 0-100, or null: the form isn't
                              scored, or answers still wait for a grader
  requester.id|unit|role      the employee who sent it, all ids; null for a
                              customer, a public link and an anonymous form
  subject.id|unit             the employee and the unit it is about, ids
  unit.id|name|type           the unit it counts for: the subject's, else the
                              requester's
  fields.<name>               what the trigger worked out when it fired
  decisions.<node id>.outcome|by|comment
                              earlier approvals and tasks
  calendar                    the organisation's weekend and holidays, read by
                              working_days_between and by no `var` path
"""

import re
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy.orm import Session

from modules.calendars import service as calendars_service
from modules.forms import behaviour, logic
from modules.forms.service import as_answered
from modules.submissions import service as submissions_service
from modules.units import repository as units_repository

_PARTS = {
    "submission": ("id", "score", "status", "attempt_number"),
    "requester": ("id", "unit", "role"),
    "subject": ("id", "unit"),
    "unit": ("id", "name", "type"),
}
_FIELD = re.compile(r"fields\.([A-Za-z][A-Za-z0-9_]{0,39})")
_DECISION = re.compile(r"decisions\.([A-Za-z0-9_-]{1,40})\.(?:outcome|by|comment)")


@dataclass(frozen=True)
class Ref:
    path: str  # as written in the rule
    root: str  # "q", "hidden", "fields", "decisions" or a key of _PARTS
    name: str  # the question's key, the field's name, the node's id...
    row: Optional[int] = None  # a grid's row or a ranking's place


def parse_ref(path: str) -> Optional[Ref]:
    """What a path reads; None when it's nothing a workflow rule may read."""
    root, _, rest = path.partition(".")
    if root in _PARTS:
        return Ref(path, root, rest) if rest in _PARTS[root] else None
    if root in ("q", "hidden"):
        try:
            ref = logic.parse_ref(path)
        except ValueError:
            return None
        return Ref(path, ref.kind, ref.name, ref.row)
    found = _FIELD.fullmatch(path) or _DECISION.fullmatch(path)
    return Ref(path, root, found.group(1)) if found else None


def paths(rule: Any) -> list[Optional[str]]:
    """Every `var` path of a valid rule, once each, in the order written.
    None stands for one that is computed, so nobody can say what it reads."""
    found: dict[Optional[str], None] = {}

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            (op, args), = node.items()
            args = args if isinstance(args, list) else [args]
            if op == "var":
                found[args[0] if isinstance(args[0], str) else None] = None
            walk(args)

    walk(rule)
    return list(found)


def is_anonymous(submission: Any) -> bool:
    """Who sent it must not be told: answered anonymously, or the form is
    anonymous now (as the audit log treats it)."""
    return submissions_service.is_anonymous_row(submission) or behaviour.is_anonymous(submission.form)


def _score(submission: Any) -> Optional[float]:
    """None while it means nothing: an unscored form stores 0, and one with
    answers left to grade a part of the score. "Below 3" must not hold for them."""
    if not submissions_service.has_score(submission):
        return None
    scores = submission.scores or {}
    if scores.get("pending") and not scores.get("overridden"):
        return None
    return submission.score


def build(
    db: Session, submission: Any, *, organisation_id: int,
    fields: Optional[dict[str, Any]] = None, decisions: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """The data for one submission. The caller has checked that it belongs to
    the organisation."""
    view = as_answered(submission)
    answers = submission.answers or {}
    anonymous = is_anonymous(submission)
    requester = None if anonymous else submission.employee
    # counted_unit falls back to the respondent's own unit, which on a small
    # unit says who answered: an anonymous response only has its subject's
    unit_id = submission.subject_unit_id if anonymous else submissions_service.counted_unit(db, submission)
    unit = units_repository.get_unit(db, unit_id) if unit_id is not None else None
    if unit is not None and unit.organisation_id != organisation_id:
        unit = None
    return {
        "q": {f.key: logic.answer_value(f, answers.get(str(f.id))) for f in view.fields if f.key},
        "hidden": dict(submission.hidden_fields or {}),
        "submission": {
            "id": submission.id,
            "score": _score(submission),
            "status": submission.status,
            "attempt_number": submission.attempt_number,
        },
        "requester": {
            "id": requester.id if requester else None,
            "unit": requester.unit_id if requester else None,
            "role": requester.role_id if requester else None,
        },
        "subject": {"id": submission.subject_employee_id, "unit": submission.subject_unit_id},
        "unit": {
            "id": unit.id if unit else None,
            "name": unit.name if unit else None,
            "type": unit.type if unit else None,
        },
        "fields": dict(fields or {}),
        "decisions": dict(decisions or {}),
        "calendar": calendars_service.rule_data(calendars_service.for_organisation(db, organisation_id)),
    }
