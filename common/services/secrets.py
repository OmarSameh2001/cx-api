"""Encrypting credentials kept in the database (T2.10.20).

    from common.services import secrets
    token = secrets.encrypt("api-key", context="connection:12:7")
    secrets.decrypt(token, context="connection:12:7")   # "api-key"
    secrets.mask("abcd1234")                            # "••••1234"

Fernet (AES-128-CBC with an HMAC) under SECRETS_KEY. The context (which
organisation and row the secret belongs to) is sealed inside the token, so a
token copied onto another organisation's row doesn't decrypt there. SECRETS_KEY
may hold several keys, comma-separated, to rotate: the first encrypts, all
decrypt. Secrets are never logged and never returned by the API.
"""

from typing import Optional

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from config import SecretsEnv as Env

_SEP = "\x1f"


class SecretsUnavailable(Exception):
    """SECRETS_KEY is not set (or not a valid key)."""


class SecretsInvalid(Exception):
    """The token isn't one this app made for this context, or its key is gone."""


def _fernet() -> MultiFernet:
    keys = [k.strip() for k in Env.SECRETS_KEY.split(",") if k.strip()]
    if not keys:
        raise SecretsUnavailable("SECRETS_KEY is not set")
    try:
        return MultiFernet([Fernet(k.encode("ascii")) for k in keys])
    except (ValueError, TypeError, UnicodeEncodeError) as exc:
        raise SecretsUnavailable("SECRETS_KEY is not a valid Fernet key") from exc


def enabled() -> bool:
    try:
        _fernet()
    except SecretsUnavailable:
        return False
    return True


def encrypt(plaintext: str, *, context: str) -> str:
    return _fernet().encrypt(f"{context}{_SEP}{plaintext}".encode("utf-8")).decode("ascii")


def decrypt(token: str, *, context: str) -> str:
    try:
        raw = _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError) as exc:
        raise SecretsInvalid("secret can't be decrypted") from exc
    sealed, sep, plaintext = raw.partition(_SEP)
    if not sep or sealed != context:
        raise SecretsInvalid("secret belongs to another record")
    return plaintext


def hint(secret: str) -> str:
    """The last four characters, kept next to the token to show it masked
    without decrypting it. Short secrets show nothing."""
    return secret[-4:] if len(secret) >= 12 else ""


def mask(shown_hint: Optional[str]) -> str:
    return "••••" + (shown_hint or "")
