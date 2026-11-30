"""Short written answers graded against their reference (T2.8.2): what the
scorer found, turned into marks by a policy.

The policy says what becomes of an answer that contradicts its reference
(another number, or the opposite). It is worked out per organisation from
layers: the system's defaults (config/GradingEnv.py), then every source
registered here, later ones winning. Where organisations set their own is not
decided yet; a source that reads it is all that needs adding:

    @policy_source
    def _from_organisation(organisation_id): return {"negation": "review"}
"""

from dataclasses import dataclass, fields, replace
from typing import Any, Callable, Literal, Optional

from loguru import logger

from common.services.text_scoring.scorer import GRADER_VERSION, ModelUnavailable, compare
from config import GradingEnv

Action = Literal["cap", "review", "off"]
ACTIONS = ("cap", "review", "off")

# what was noticed about an answer, as stored in scores["text"]
NUMBER, NEGATION, UNAVAILABLE = "number", "negation", "unavailable"
# the grader that gave the scores from before versions were stored
UNVERSIONED = 1


@dataclass(frozen=True)
class MismatchPolicy:
    """`cap`: the answer earns at most this share of its marks; `review`: it
    waits for a grader; `off`: the contradiction is ignored."""
    number: Action = "cap"
    negation: Action = "cap"
    cap: float = 0.3


PolicySource = Callable[[Optional[int]], Optional[dict[str, Any]]]
_sources: list[PolicySource] = []


def policy_source(source: PolicySource) -> PolicySource:
    """Adds a layer: organisation id -> the settings it overrides, or None."""
    _sources.append(source)
    return source


def _valid(name: str, value: Any) -> bool:
    if name == "cap":
        return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1
    return value in ACTIONS


def _layered(policy: MismatchPolicy, overrides: Optional[dict[str, Any]], origin: str) -> MismatchPolicy:
    known = {f.name for f in fields(MismatchPolicy)}
    kept = {}
    for name, value in (overrides or {}).items():
        if name in known and _valid(name, value):
            kept[name] = value
        else:
            # a bad setting must not stop answers being graded
            logger.warning("grading policy: {}={!r} from {} ignored", name, value, origin)
    return replace(policy, **kept) if kept else policy


def policy_for(organisation_id: Optional[int]) -> MismatchPolicy:
    policy = _layered(MismatchPolicy(), {
        "number": GradingEnv.GRADING_NUMBER_MISMATCH,
        "negation": GradingEnv.GRADING_NEGATION_MISMATCH,
        "cap": GradingEnv.GRADING_MISMATCH_CAP,
    }, "the environment")
    for source in _sources:
        policy = _layered(policy, source(organisation_id), getattr(source, "__name__", "a source"))
    return policy


@dataclass(frozen=True)
class TextMark:
    """One answer's mark. `share` is None while it waits for a grader."""
    share: Optional[float]
    grader: int = GRADER_VERSION
    # the contradiction found, or why there's no share
    flag: Optional[str] = None

    def as_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {"share": self.share, "grader": self.grader}
        if self.flag:
            data["flag"] = self.flag
        return data


def read_mark(data: Any) -> Optional[TextMark]:
    """A stored mark, or None when there's none that still stands: one the
    model couldn't be reached for is worth another try."""
    if not isinstance(data, dict) or data.get("flag") == UNAVAILABLE:
        return None
    share = data.get("share")
    if share is not None and (isinstance(share, bool) or not isinstance(share, (int, float))):
        return None
    return TextMark(share=share, grader=data.get("grader") or UNVERSIONED, flag=data.get("flag"))


def mark(answer: str, reference: str, policy: MismatchPolicy) -> TextMark:
    try:
        found = compare(answer, reference)
    except ModelUnavailable as e:
        logger.warning("text answer left for a grader: {}", e)
        return TextMark(share=None, flag=UNAVAILABLE)
    share, flag = found.share, None
    for mismatch, action, name in (
        (found.number_mismatch, policy.number, NUMBER),
        (found.negation_mismatch, policy.negation, NEGATION),
    ):
        if not mismatch or action == "off":
            continue
        flag = flag or name
        if action == "review":
            return TextMark(share=None, flag=name)
        share = min(share, policy.cap)
    return TextMark(share=share, flag=flag)
