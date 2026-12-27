"""What a chart can be made of (T3.8.1, T3.8.2): the fields of a form's
responses. The compiler takes only fields listed here, so a question left out
(written answers, contact details, files...) can't be reached by any query: it
is refused like a field that doesn't exist.
"""

from dataclasses import dataclass
from typing import Any, Iterable, Optional

from common import i18n
from modules.forms import logic
from modules.forms.dto import read_config
from modules.forms.logic import OTHER
from modules.forms.service import published
from modules.submissions.answer_rules import point_range

ANSWERS = "answers."

# question type -> (field type, dimension, measure)
QUESTION_TYPES = {
    **{t: ("choice", True, False) for t in ("single_choice", "multi_choice", "dropdown", "image_choice", "lookup")},
    "boolean": ("boolean", True, False),
    "date": ("date", True, False),
    **{t: ("number", True, True) for t in ("scale", "nps", "rating")},
    **{t: ("number", False, True) for t in ("number", "currency", "slider")},
}
# answered from options, or with a text of the respondent's own ("Other")
OPTION_TYPES = ("single_choice", "multi_choice", "dropdown", "image_choice")


@dataclass(frozen=True)
class SourceField:
    name: str
    type: str
    label: str = ""
    dimension: bool = True
    measure: bool = False
    multiple: bool = False
    options: Optional[list[dict[str, Any]]] = None
    question_type: Optional[str] = None
    # the question's key; None for the fields every form has
    key: Optional[str] = None
    config: Optional[dict] = None
    # every option any version of the form had. Another answer is a text
    # somebody typed, which is never returned
    offered: frozenset[str] = frozenset()


SHARED = (
    SourceField("submitted_at", "date"),
    SourceField("unit", "unit"),
    SourceField("branch", "branch"),
    SourceField("employee", "employee"),
    SourceField("status", "status"),
    # final scores only
    SourceField("score", "number", dimension=False, measure=True),
    # clock hours from sending to the decision of a review (not working hours)
    SourceField("decision_hours", "number", dimension=False, measure=True),
)
SHARED_DIMENSIONS = frozenset(f.name for f in SHARED if f.dimension)


@dataclass(frozen=True)
class Offered:
    """What the versions of a form offered for one question."""
    options: frozenset[str] = frozenset()
    several: bool = False


def merge_offered(rows: Iterable[tuple[str, Any, Any]]) -> dict[str, Offered]:
    """By question key, from each version's (key, options, config)."""
    found: dict[str, Offered] = {}
    for key, options, config in rows:
        so_far = found.get(key, Offered())
        texts = {o for o in options if isinstance(o, str)} if isinstance(options, list) else set()
        found[key] = Offered(
            # several-choice answers are stored without spaces around them
            options=so_far.options | texts | {t.strip() for t in texts},
            several=so_far.several or (isinstance(config, dict) and config.get("multiple") is True),
        )
    return found


def other_label(locale: str) -> str:
    return i18n.t("dashboards.other", locale)


def _options(question, several: bool, locale: str) -> Optional[list[dict[str, Any]]]:
    if question.type in OPTION_TYPES:
        # several answers are stored without spaces around them, one as it is
        texts = dict.fromkeys(o.strip() if several else o for o in question.options or [])
        out = [{"value": o, "label": o} for o in texts]
        if getattr(read_config(question.type, question.config), "allow_other", False):
            out.append({"value": OTHER, "label": other_label(locale)})
        return out
    if question.type in ("scale", "nps", "rating"):
        low, high = point_range(question)
        return [{"value": p, "label": str(p)} for p in range(low, high + 1)]
    return None


def fields_of(form, offered: dict[str, Offered], locale: str = "en") -> dict[str, SourceField]:
    """The form's fields by name, questions in the order they are asked. The
    published version's, else the draft's."""
    view = published(form) or form
    fields = {f.name: f for f in SHARED}
    for question in logic.ordered_fields(view):
        if question.type not in QUESTION_TYPES:
            continue
        # a day without its year has no place on a time axis
        if question.type == "date" and not getattr(read_config("date", question.config), "include_year", True):
            continue
        key = question.key or str(question.id)
        type_, dimension, measure = QUESTION_TYPES[question.type]
        # with no version published, the draft is all there is
        known = offered.get(key) or merge_offered([(key, question.options, question.config)])[key]
        several = question.type == "multi_choice" or (question.type == "image_choice" and known.several)
        fields[ANSWERS + key] = SourceField(
            name=ANSWERS + key, type=type_, label=question.question, dimension=dimension, measure=measure,
            multiple=several, options=_options(question, several, locale), question_type=question.type, key=key, config=question.config,
            offered=known.options,
        )
    return fields


def snapshot_of(form, fields: dict[str, SourceField]) -> dict[str, Any]:
    return {
        "form_version_id": form.current_version_id,
        "fields": [{"key": f.name, "type": f.type, "label": f.label} for f in fields.values()],
    }
