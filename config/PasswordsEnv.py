"""Password reset and change (see modules/passwords)."""

import os

from dotenv import load_dotenv

from config import AuthEnv

load_dotenv()


def _int(name: str, default: str) -> int:
    return int(os.getenv(name, default))


# Reset links are signed with a key of their own, derived from the JWT secret,
# so a reset token can never pass for an access, refresh or sign-in ticket.
PASSWORD_RESET_SECRET = os.getenv("PASSWORD_RESET_SECRET", AuthEnv.JWT_SECRET + ":password-reset")
# how long an emailed link works (it also dies once used or the account is disabled)
PASSWORD_RESET_TOKEN_MINUTES = _int("PASSWORD_RESET_TOKEN_MINUTES", "60")

# --- rate limits --------------------------------------------------------------------
# "Forgot password" asks: per IP (429 above it) and per email (above it the
# answer is the same 202, but no email is sent, so a stranger can't flood
# someone's inbox and the answer never reveals anything)
PASSWORD_FORGOTS_PER_HOUR_PER_IP = _int("PASSWORD_FORGOTS_PER_HOUR_PER_IP", "20")
PASSWORD_FORGOTS_PER_HOUR_PER_EMAIL = _int("PASSWORD_FORGOTS_PER_HOUR_PER_EMAIL", "3")
# trying reset tokens (guessing a signature is hopeless, but still bounded)
PASSWORD_RESETS_PER_MINUTE_PER_IP = _int("PASSWORD_RESETS_PER_MINUTE_PER_IP", "20")
# wrong "current password" answers when changing it, per employee
PASSWORD_CHANGE_FAILURES = _int("PASSWORD_CHANGE_FAILURES", "5")
PASSWORD_CHANGE_FAILURE_WINDOW_MINUTES = _int("PASSWORD_CHANGE_FAILURE_WINDOW_MINUTES", "15")
# links an admin sends to one employee
PASSWORD_ADMIN_LINKS_PER_HOUR_PER_EMPLOYEE = _int("PASSWORD_ADMIN_LINKS_PER_HOUR_PER_EMPLOYEE", "5")
