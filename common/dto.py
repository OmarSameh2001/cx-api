import re
from typing import Annotated, Any, Generic, TypeVar

from pydantic import AfterValidator, BaseModel, model_validator

T = TypeVar("T")

# Postgres text can't hold NUL, and a lone surrogate (\ud800, from a JSON
# "\ud800" escape) can't be encoded as UTF-8: both would be a 500 on save.
# Arabic, emoji (pairs are one character once decoded) and the rest pass.
_BAD_TEXT = re.compile("[\u0000\ud800-\udfff]")
BAD_TEXT_MESSAGE = "Text can't contain null or invalid characters"


def is_clean_text(text: str) -> bool:
    return _BAD_TEXT.search(text) is None


def _walk(value: Any) -> None:
    if isinstance(value, str):
        if not is_clean_text(value):
            raise ValueError(BAD_TEXT_MESSAGE)
    elif isinstance(value, dict):
        for key, item in value.items():
            _walk(key)
            _walk(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _walk(item)


def _clean(text: str) -> str:
    _walk(text)
    return text


# for a single text field, or a query/path parameter
CleanStr = Annotated[str, AfterValidator(_clean)]


class CleanModel(BaseModel):
    """A request body whose every string (at any depth, keys included) is
    free of NUL and lone surrogates: otherwise a 422 (validation.bad_text)."""

    @model_validator(mode="before")
    @classmethod
    def _text_is_clean(cls, data: Any) -> Any:
        _walk(data)
        return data


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    limit: int
    offset: int
