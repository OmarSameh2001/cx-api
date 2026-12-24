"""Fingerprints of drafts, for If-Match: a save sent with an older one was
made over a newer draft, e.g. from another tab, and must not overwrite it."""

import hashlib
import json
from typing import Any, Mapping, Optional


def fingerprint(state: Mapping[str, Any]) -> str:
    """The same for the same content, whatever the order of its keys."""
    text = json.dumps(state, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def wanted_by(if_match: Optional[str]) -> Optional[str]:
    """The fingerprint an If-Match header names. None when it names none:
    missing, empty, or "*" (any)."""
    wanted = (if_match or "").strip().strip('"')
    return wanted if wanted and wanted != "*" else None
