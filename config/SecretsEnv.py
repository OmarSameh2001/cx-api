"""The key that encrypts credentials stored in the database (connectors)."""

import os

from dotenv import load_dotenv

load_dotenv()

# A Fernet key (32 url-safe base64 bytes). Several, comma-separated, rotate it:
# the first encrypts, every one decrypts. Without it nothing can be stored.
SECRETS_KEY = os.getenv("SECRETS_KEY", "").strip()
