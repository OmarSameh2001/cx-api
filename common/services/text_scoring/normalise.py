"""Text as grading compares it (T2.8.2): one spelling for the many ways the
same words are typed in Arabic and English, then words cut to a common stem."""

import re
import unicodedata

from py_rust_stemmers import SnowballStemmer

# tashkeel, Quranic marks, the tatweel and the dagger alef
_MARKS = re.compile("[ؐ-ؚـً-ٰٟۖ-ۭ]")
# zero-width and text-direction characters
_INVISIBLE = re.compile("[­​-‏‪-‮⁠-⁩﻿]")
_LETTERS = str.maketrans({
    "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي",
    # letters from Persian and Urdu keyboards
    "ی": "ي", "ک": "ك", "ھ": "ه", "ہ": "ه",
    "’": "'", "٪": "%", "٫": ".", "٬": ",",
})
_WORD = re.compile(r"[^\W_]+(?:'[^\W_]+)?")
_ARABIC = re.compile("[؀-ۿ]")
_LATIN = re.compile("[a-z]")

_english = SnowballStemmer("english")

# words that say nothing about whether an answer is right. Negations are
# never here: they are compared on their own (contradictions.py).
_STOP_EN = frozenset(
    "a an the is are was were be been being am i we you they he she it its this that these those my our your "
    "their his her us them of to in on at by for from with as and or then so if will would shall should can could "
    "may must do does did has have had there up".split()
)
_STOP_AR = frozenset(
    "في من على علي الى الي عن مع ان انه انها هو هي هم نحن انا ثم او و ف ب ل ك هذا هذه ذلك تلك التي الذي الذين "
    "كان كانت يكون تكون قد يتم تم يجب لازم ما بعدين ال".split()
)

_PREFIXES = ("وبال", "وال", "بال", "كال", "فال", "ولل", "لل", "ال")
_SUFFIXES = ("اتها", "اته", "ات", "ون", "ين", "ان", "ها", "هم", "نا", "ته", "يه", "ه", "ي")


def normalise(text: str) -> str:
    """Lower case, one spelling per letter, plain digits, no diacritics."""
    text = unicodedata.normalize("NFKC", text).casefold()
    text = _MARKS.sub("", _INVISIBLE.sub("", text)).translate(_LETTERS)
    # Arabic-Indic and other digits
    return "".join(str(unicodedata.decimal(c)) if c.isdecimal() and not c.isascii() else c for c in text)


def words(text: str) -> list[str]:
    """The words of already normalised text."""
    return _WORD.findall(text)


def is_arabic(text: str) -> bool:
    """More Arabic than Latin letters."""
    text = text.casefold()
    return len(_ARABIC.findall(text)) > len(_LATIN.findall(text))


def _stem_arabic(word: str) -> str:
    """A light stem: the article and common endings go, the root stays."""
    for prefix in _PREFIXES:
        if word.startswith(prefix) and len(word) - len(prefix) >= 3:
            word = word[len(prefix):]
            break
    else:
        # "and", "by", "for" written onto the word
        if word[0] == "و" and len(word) >= 5:
            word = word[1:]
        elif word[0] in "بل" and len(word) >= 6:
            word = word[1:]
    for suffix in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def stem(word: str) -> str:
    if _ARABIC.match(word):
        return _stem_arabic(word)
    return _english.stem_word(word.split("'")[0])


def content_stems(text: str) -> list[str]:
    """The stems of the words that carry meaning, or of all the words when
    none do."""
    all_words = words(normalise(text))
    kept = [w for w in all_words if w not in _STOP_EN and w not in _STOP_AR]
    return [stem(w) for w in (kept or all_words)]
