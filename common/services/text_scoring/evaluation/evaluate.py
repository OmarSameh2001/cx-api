"""The grader measured on labelled answers (T2.8.3).

cases.json holds references with right (1), partly right (0.5) and wrong (0)
answers, in Arabic (with spoken Egyptian) and English. "tune" cases may be
used to set the scorer's numbers; "held_out" ones never are.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

CASES = Path(__file__).parent / "cases.json"

# what the held-out half must reach, per language
REQUIRED = {
    "ar": {"right": 0.65, "wrong": 0.30, "ranking": 0.80},
    "en": {"right": 0.70, "wrong": 0.25, "ranking": 0.88},
}


@dataclass
class Result:
    language: str
    split: str
    # average share given to right, partly right and wrong answers
    right: float
    partial: float
    wrong: float
    # how often a right answer scores above a wrong one (a tie counts half)
    ranking: float
    # average distance from the label
    error: float
    count: int
    worst: list[tuple[float, float, str, str]] = field(default_factory=list)


def load_cases() -> list[dict]:
    return json.loads(CASES.read_text(encoding="utf-8"))


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def evaluate(score: Callable[[str, str], float], *, worst: int = 5) -> list[Result]:
    """`score(answer, reference)` gives 0.0-1.0, as a respondent would get."""
    rows: dict[tuple[str, str], list[tuple[float, float, str, str]]] = {}
    for case in load_cases():
        for answer in case["answers"]:
            given = score(answer["text"], case["reference"])
            rows.setdefault((case["language"], case["split"]), []).append(
                (answer["grade"], given, answer["text"], case["reference"])
            )
    results = []
    for (language, split), group in sorted(rows.items()):
        by_label = {label: [s for g, s, _, _ in group if g == label] for label in (1.0, 0.5, 0.0)}
        pairs = [(r, w) for r in by_label[1.0] for w in by_label[0.0]]
        results.append(Result(
            language=language, split=split, count=len(group),
            right=_mean(by_label[1.0]), partial=_mean(by_label[0.5]), wrong=_mean(by_label[0.0]),
            ranking=_mean([1.0 if r > w else 0.5 if r == w else 0.0 for r, w in pairs]),
            error=_mean([abs(g - s) for g, s, _, _ in group]),
            worst=sorted(group, key=lambda r: -abs(r[0] - r[1]))[:worst],
        ))
    return results


def shortfalls(results: list[Result]) -> list[str]:
    """What the held-out half falls short on; empty means it passes."""
    problems = []
    for r in results:
        if r.split != "held_out":
            continue
        need = REQUIRED[r.language]
        if r.right < need["right"]:
            problems.append(f"{r.language}: right answers average {r.right:.2f}, under {need['right']:.2f}")
        if r.wrong > need["wrong"]:
            problems.append(f"{r.language}: wrong answers average {r.wrong:.2f}, over {need['wrong']:.2f}")
        if r.ranking < need["ranking"]:
            problems.append(f"{r.language}: ranking {r.ranking:.2f}, under {need['ranking']:.2f}")
    return problems
