"""Lets the two database roles (E3.2) sign in: `python scripts.py db:roles`.

The migration creates `cx_app` and `cx_system` without a password, because it
is in git. This gives each a generated one and writes the URLs to use them to
FILE. A password is never printed, and never sent to the database either:
Supabase logs ALTER ROLE statements, so they carry only its verifier.
"""

import base64
import hashlib
import hmac
import os
import secrets
from pathlib import Path
from typing import Optional

from sqlalchemy import Engine, make_url, text

from migrations import rls

# .gitignore covers every file named .env, in any folder
FILE = Path(__file__).parent / "db-roles" / ".env"


class RolesError(Exception):
    pass


def url_for(current: str, role: str, password: str) -> str:
    """The same URL signed in as `role`. Through Supabase's pooler a username
    carries the project: postgres.<project-ref>."""
    url = make_url(current)
    _, dot, project = (url.username or "").partition(".")
    return url.set(username=f"{role}{dot}{project}", password=password).render_as_string(hide_password=False)


def verifier(password: str, salt: Optional[bytes] = None, iterations: int = 4096) -> str:
    """What Postgres stores for a password (SCRAM-SHA-256), as psql's
    \\password works it out. Only for ASCII passwords."""
    salt = salt or os.urandom(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("ascii"), salt, iterations)
    stored_key = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    server_key = hmac.digest(salted, b"Server Key", "sha256")

    def b64(raw: bytes) -> str:
        return base64.b64encode(raw).decode("ascii")

    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


def set_logins(owner: Engine, current: str, file: Path = FILE) -> None:
    """`owner`: an engine signed in as the role that created these two.
    `current`: the URL the API uses now."""
    passwords = {role: secrets.token_urlsafe(32) for role in (rls.APP, rls.SYSTEM)}
    written = False
    try:
        with owner.begin() as connection:
            for role, password in passwords.items():
                connection.execute(
                    text(f"ALTER ROLE {role} LOGIN PASSWORD :verifier"), {"verifier": verifier(password)}
                )
            # before the commit, so there is never a password nobody has
            file.parent.mkdir(exist_ok=True)
            file.write_text(
                "# Written by `python scripts.py db:roles`. Copy both to where the API runs,\n"
                "# then delete this file. ENVIRONMENT.md has the steps.\n"
                f"DATABASE_URL={url_for(current, rls.APP, passwords[rls.APP])}\n"
                f"SYSTEM_DATABASE_URL={url_for(current, rls.SYSTEM, passwords[rls.SYSTEM])}\n",
                encoding="utf-8",
            )
            written = True
    except Exception as exc:
        if written:
            file.unlink(missing_ok=True)
        # only the kind of error: a driver's message can quote the statement
        kind = type(getattr(exc, "orig", None) or exc).__name__
        hint = ": the roles don't exist yet, run db:upgrade first" if kind == "UndefinedObject" else ""
        raise RolesError(f"couldn't set the passwords ({kind}){hint}") from None
