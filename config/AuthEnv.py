import os
from typing import Literal, cast

from dotenv import load_dotenv
from loguru import logger

load_dotenv()

SameSite = Literal["lax", "strict", "none"]


JWT_SECRET = os.getenv("JWT_SECRET", "dev-insecure-change-me")
JWT_REFRESH_SECRET = os.getenv("JWT_REFRESH_SECRET", JWT_SECRET + ":refresh")
JWT_ALGORITHM = os.getenv("JWT_ALGORITHM", "HS256")
JWT_ISSUER = os.getenv("JWT_ISSUER", "cx-api")

ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "15"))
REFRESH_TOKEN_EXPIRE_DAYS = int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", "30"))
MAX_REFRESH_TOKENS_PER_USER = int(os.getenv("MAX_REFRESH_TOKENS_PER_USER", "5"))

REFRESH_COOKIE_NAME = os.getenv("REFRESH_COOKIE_NAME", "refresh_token")
REFRESH_COOKIE_PATH = os.getenv("REFRESH_COOKIE_PATH", "/auth")
ACCESS_COOKIE_NAME = os.getenv("ACCESS_COOKIE_NAME", "access_token")
ACCESS_COOKIE_PATH = os.getenv("ACCESS_COOKIE_PATH", "/")
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "false").lower() == "true"
_samesite = os.getenv("COOKIE_SAMESITE", "lax").lower()
if _samesite not in ("lax", "strict", "none"):
    _samesite = "lax"
COOKIE_SAMESITE = cast(SameSite, _samesite)
COOKIE_DOMAIN = os.getenv("COOKIE_DOMAIN") or None

# How many proxies in front of the API add an X-Forwarded-For entry (Vercel:
# 1). The caller's IP is the entry that many places from the right; entries
# further left were sent by the client and can be anything. 0 ignores the
# header (the API is reached directly), so nobody can pick their own IP to
# get round the per-IP limits.
TRUSTED_PROXY_COUNT = max(0, int(os.getenv("TRUSTED_PROXY_COUNT", "1")))

# Production is where the login cookies must be Secure (COOKIE_SECURE=true).
IS_PRODUCTION = COOKIE_SECURE

DEFAULT_JWT_SECRET = "dev-insecure-change-me"
MIN_SECRET_BYTES = 32


def secret_problems() -> list[str]:
    """Why the signing secrets can't be trusted (empty when they can)."""
    problems = []
    if JWT_SECRET == DEFAULT_JWT_SECRET:
        problems.append("JWT_SECRET is not set (the built-in default lets anyone forge a login)")
    if len(JWT_SECRET.encode()) < MIN_SECRET_BYTES:
        problems.append(f"JWT_SECRET is shorter than {MIN_SECRET_BYTES} bytes")
    if "JWT_REFRESH_SECRET" in os.environ and len(JWT_REFRESH_SECRET.encode()) < MIN_SECRET_BYTES:
        problems.append(f"JWT_REFRESH_SECRET is shorter than {MIN_SECRET_BYTES} bytes")
    return problems


def check_secrets() -> None:
    """Production refuses to start with a weak secret; dev only warns."""
    problems = secret_problems()
    if not problems:
        return
    if IS_PRODUCTION:
        raise RuntimeError("Refusing to start in production: " + "; ".join(problems))
    logger.warning("INSECURE DEV SETTINGS (production would refuse to start): {}", "; ".join(problems))


check_secrets()
