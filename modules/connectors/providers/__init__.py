"""The provider registry (T2.10.20): one file per outside system.

To add a provider, drop a file in this folder that defines its class
(see base.Provider) and ends with `register(MyProvider())`. Every module here
is imported on first use, so nothing else needs to change.
"""

import importlib
import pkgutil
from typing import Optional

from .base import Provider

_providers: dict[str, Provider] = {}
_loaded = False


def register(provider: Provider) -> Provider:
    _providers[provider.key] = provider
    return provider


def _load() -> None:
    global _loaded
    if _loaded:
        return
    for module in pkgutil.iter_modules(__path__):
        if module.name != "base":
            importlib.import_module(f"{__name__}.{module.name}")
    # only now: another request meanwhile loads them too, and doesn't find the list empty
    _loaded = True


def get(key: str) -> Optional[Provider]:
    _load()
    return _providers.get(key)


def all_providers() -> list[Provider]:
    _load()
    return sorted(_providers.values(), key=lambda p: p.key)
