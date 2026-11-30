"""Answers that read like the reference but say something else: another
number, or the opposite. Similarity can't tell them apart ("30 days" and "14
days" are nearly the same sentence), so they are looked for by themselves."""

import re

from .normalise import normalise, words

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_TOKEN = re.compile(r"\d+(?:[.,]\d+)*|[^\W\d_]+")
_THOUSANDS = re.compile(r"\d{1,3}(,\d{3})+(\.\d+)?")

# minutes in each unit, so "24 hours" and "one day" are the same length.
# Spelt as normalise() leaves them.
_UNITS = {
    1: "minute minutes min mins دقيقه دقايق دقيقتين",
    60: "hour hours hr hrs ساعه ساعات ساعتين",
    1440: "day days يوم يوما ايام يومين",
    10080: "week weeks اسبوع اسابيع اسبوعين اسبوعا",
    43200: "month months شهر شهور اشهر شهرين شهرا",
    525600: "year years سنه سنوات سنين سنتين عام اعوام عامين",
}
_UNIT_MINUTES = {w: m for m, names in _UNITS.items() for w in names.split()}
# one word for two of them
_DUALS = frozenset("دقيقتين ساعتين يومين اسبوعين شهرين سنتين عامين".split())
# read as numbers only next to a unit: "one" and "a" mean too many things
_NUMBER_WORDS = {
    w: n
    for n, names in {
        1: "one a an واحد واحده", 2: "two اثنين اثنان اتنين", 3: "three ثلاثه ثلاث تلاته", 4: "four اربعه اربع",
        5: "five خمسه خمس", 6: "six سته ست", 7: "seven سبعه سبع", 8: "eight ثمانيه ثمان تمانيه",
        9: "nine تسعه تسع", 10: "ten عشره عشر", 12: "twelve", 14: "fourteen", 15: "fifteen",
        20: "twenty عشرين عشرون", 30: "thirty ثلاثين ثلاثون", 60: "sixty ستين ستون", 90: "ninety تسعين تسعون",
    }.items()
    for w in names.split()
}
# "7 working days" isn't the same length as "7 days"
_WORKING = frozenset("working business عمل".split())

_NEGATIONS = frozenset(
    "not no never none cannot nor neither "
    "لا لن لم ليس ليست ليسوا مش مو موب ماهو ممنوع".split()
)
# phrases with a negation in them that deny nothing
_NOT_NEGATIONS = re.compile(r"\b(?:لا بد|لابد|لا شك|لا يزال|not only|no later than|no more than|no less than)\b")
# they deny one part ("without interrupting"), which the other text may say
# with "not" or in its own words: no telling, so nothing is flagged
_PARTIAL = frozenset("without بدون دون غير بلا".split())


def _clean(text: str) -> str:
    return _NOT_NEGATIONS.sub(" ", normalise(text))


def _as_float(token: str) -> float:
    if _THOUSANDS.fullmatch(token):
        token = token.replace(",", "")
    token = token.replace(",", ".")
    return float(token) if token.count(".") <= 1 else float(token.replace(".", ""))


def _quantities(text: str) -> set[tuple[str, float]]:
    """The numbers in the text; lengths of time in minutes."""
    tokens = _TOKEN.findall(normalise(text))
    found: set[tuple[str, float]] = set()
    for i, token in enumerate(tokens):
        if token in _DUALS:
            found.add(("time", 2.0 * _UNIT_MINUTES[token]))
            continue
        rest = tokens[i + 1:i + 3]
        working = any(w in _WORKING for w in rest)
        unit = next((w for w in rest[:2 if rest and rest[0] in _WORKING else 1] if w in _UNIT_MINUTES), None)
        if _NUMBER.fullmatch(token):
            number = _as_float(token)
        elif token in _NUMBER_WORDS:
            number = float(_NUMBER_WORDS[token])
            before = tokens[i - 1] if i else ""
            if unit is None and before in _UNIT_MINUTES and before not in _DUALS:
                unit = before  # "يوم واحد"
            if unit is None:
                continue
        else:
            continue
        if unit is None or working:
            found.add(("working" if working and unit else "number", number))
        else:
            found.add(("time", number * _UNIT_MINUTES[unit]))
    return found


def numbers_differ(answer: str, reference: str) -> bool:
    """The answer gives a number the reference doesn't, in place of one it
    does. Leaving a number out isn't a contradiction, nor is adding one."""
    given, wanted = _quantities(answer), _quantities(reference)
    if not (given - wanted and wanted - given):
        return False
    # "14" for "14 days": the same number, its unit left out
    plain = {n for kind, n in given if kind == "number"}
    literal = {_as_float(t) for t in _NUMBER.findall(normalise(reference))}
    return not (plain and plain <= literal and plain == {n for _, n in given})


def only_a_quantity(text: str) -> bool:
    """"15%", "14 days": a number and its unit, nothing else to get right."""
    tokens = _TOKEN.findall(normalise(text))
    return any(_NUMBER.fullmatch(t) for t in tokens) and all(
        _NUMBER.fullmatch(t) or t in _UNIT_MINUTES or t in _WORKING for t in tokens
    )


def _negated(text: str) -> bool:
    for word in words(_clean(text)):
        if word in _NEGATIONS or word.endswith("n't"):
            return True
        # "ولا", "فلم": and/so written onto the negation
        if word[0] in "وف" and word[1:] in _NEGATIONS:
            return True
        # spoken Egyptian "مايروحش"
        if word.startswith("ما") and word.endswith("ش") and len(word) >= 6:
            return True
    return False


def negation_differs(answer: str, reference: str) -> bool:
    """One of them says "not" and the other doesn't."""
    if any(w in _PARTIAL for text in (answer, reference) for w in words(normalise(text))):
        return False
    return _negated(answer) != _negated(reference)
