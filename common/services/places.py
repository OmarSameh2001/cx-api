"""Countries and cities for the picker questions (E2.10, T2.10.10).

Static data shipped with the app (common/data/places): countries with their
CLDR names, and the main cities of the first markets. Answers store the
code (EG, SA-riyadh); a name is shown in the reader's language.
"""

import json
from functools import lru_cache
from pathlib import Path
from typing import Optional

DATA = Path(__file__).resolve().parents[1] / "data" / "places"


@lru_cache
def _countries() -> dict[str, dict[str, str]]:
    rows = json.loads((DATA / "countries.json").read_text(encoding="utf-8"))["countries"]
    return {r["code"]: {"en": r["en"], "ar": r["ar"]} for r in rows}


@lru_cache
def _cities() -> dict[str, dict[str, str]]:
    data = json.loads((DATA / "cities.json").read_text(encoding="utf-8"))["cities"]
    return {code: {"en": en, "ar": ar, "country": country} for country, rows in data.items() for code, en, ar in rows}


def _name(names: dict[str, str], locale: Optional[str]) -> str:
    return names.get(locale or "en") or names["en"]


def is_country(code: str) -> bool:
    return code in _countries()


def is_city(code: str, country: Optional[str] = None) -> bool:
    city = _cities().get(code)
    return city is not None and (country is None or city["country"] == country)


def countries_with_cities() -> list[str]:
    return sorted({c["country"] for c in _cities().values()})


def label(kind: str, code: str, locale: Optional[str] = None) -> Optional[str]:
    """A country's or city's name, or None for a code that isn't one."""
    names = (_countries() if kind == "country" else _cities()).get(code)
    return _name(names, locale) if names else None


def search(
    kind: str, text: str = "", *, country: Optional[str] = None, locale: Optional[str] = None, limit: int = 50,
) -> list[tuple[str, str]]:
    """(code, name) of the countries or cities whose name (in either
    language) or code contains `text`, in the reader's language, by name."""
    wanted = text.strip().casefold()
    rows = _countries() if kind == "country" else {
        k: v for k, v in _cities().items() if country is None or v["country"] == country
    }
    found = [
        (code, _name(names, locale))
        for code, names in rows.items()
        if not wanted or wanted in code.casefold() or any(wanted in n.casefold() for k, n in names.items() if k != "country")
    ]
    return sorted(found, key=lambda cn: cn[1])[:limit]
