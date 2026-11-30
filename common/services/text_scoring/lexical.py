"""How many of the reference's words an answer uses."""

from difflib import SequenceMatcher

from .normalise import content_stems

# a misspelt word counts for how alike it is, from here up
_CLOSE = 0.8
# missing words matter more than extra ones
_BETA = 2.0
# words compared: more than any short answer needs, and a bound on the work
_MAX_WORDS = 200


def _closeness(a: str, b: str) -> float:
    if a == b:
        return 1.0
    # short words and numbers differ by a letter and mean something else
    if min(len(a), len(b)) < 4 or a.isdigit() or b.isdigit():
        return 0.0
    ratio = SequenceMatcher(None, a, b, autojunk=False).ratio()
    return ratio if ratio >= _CLOSE else 0.0


def word_overlap(answer: str, reference: str) -> float:
    """0.0-1.0: the share of the reference's words in the answer, weighed
    with the share of the answer's words in the reference (F-beta). Each word
    is matched once, so repeating one earns nothing."""
    wanted = content_stems(reference)[:_MAX_WORDS]
    given = content_stems(answer)[:_MAX_WORDS]
    if not wanted or not given:
        return 0.0
    total_given = len(given)
    matched = 0.0
    missing: list[str] = []
    for word in wanted:  # exact ones first, so a typo can't take their place
        if word in given:
            given.remove(word)
            matched += 1.0
        else:
            missing.append(word)
    for word in missing:
        best = max(given, key=lambda g: _closeness(word, g), default=None)
        close = _closeness(word, best) if best is not None else 0.0
        if close > 0:
            given.remove(best)
            matched += close
    if not matched:
        return 0.0
    recall, precision = matched / len(wanted), matched / total_given
    return (1 + _BETA**2) * precision * recall / (_BETA**2 * precision + recall)
