"""How well a short written answer matches its reference answer (T2.8.2)."""

from dataclasses import dataclass

from .contradictions import negation_differs, numbers_differ, only_a_quantity
from .embeddings import ModelUnavailable, similarity
from .lexical import word_overlap
from .normalise import content_stems, normalise, words

__all__ = ["GRADER_VERSION", "Comparison", "ModelUnavailable", "compare"]

# Stored with every score it gives. Raise it when anything that changes
# scores changes: the model, the words, the numbers below. 1 is what scores
# from before versions were stored count as.
GRADER_VERSION = 2

# Set on the tuning half of evaluation/cases.json; `scripts.py grading:eval`
# measures them on both halves.
WORDS_WEIGHT = 0.25
# a reference of one or two words: which words matters more
SHORT_WORDS_WEIGHT = 0.3
SHORT_REFERENCE = 2
# blended similarity up to which an answer earns nothing, and from
# which it earns everything
EARNS_NOTHING = 0.4
EARNS_ALL = 0.7
# with less of the reference's wording than this, an answer makes its own
# sentence, and a "not" in it says nothing about the reference's
NEGATION_MIN_OVERLAP = 0.15


@dataclass(frozen=True)
class Comparison:
    share: float  # 0.0-1.0 of the marks, contradictions aside
    number_mismatch: bool = False
    negation_mismatch: bool = False


def _same(answer: str, reference: str) -> bool:
    answer, reference = (normalise(t).strip().rstrip(" .!?؟،,؛;") for t in (answer, reference))
    if answer == reference:
        return bool(reference)
    # other punctuation aside, unless it makes the number: "1.5" isn't "15"
    if any(c.isdigit() for c in reference):
        return False
    return bool(words(reference)) and words(answer) == words(reference)


def compare(answer: str, reference: str) -> Comparison:
    """Raises ModelUnavailable when it takes the model and it can't be used."""
    if not answer or not answer.strip() or not reference or not reference.strip():
        return Comparison(0.0)
    if _same(answer, reference):
        return Comparison(1.0)  # the same words: no model needed
    another_number = numbers_differ(answer, reference)
    if another_number and only_a_quantity(reference):
        return Comparison(0.0, number_mismatch=True)  # the number was the whole answer
    overlap = word_overlap(answer, reference)
    weight = SHORT_WORDS_WEIGHT if len(content_stems(reference)) <= SHORT_REFERENCE else WORDS_WEIGHT
    blended = weight * overlap + (1 - weight) * similarity(answer, reference)
    share = (blended - EARNS_NOTHING) / (EARNS_ALL - EARNS_NOTHING)
    return Comparison(
        share=min(1.0, max(0.0, share)),
        number_mismatch=another_number,
        negation_mismatch=overlap >= NEGATION_MIN_OVERLAP and negation_differs(answer, reference),
    )
