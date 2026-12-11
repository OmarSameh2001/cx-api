"""Connectors to outside systems such as Odoo (T2.10.20)."""

import os

from dotenv import load_dotenv

load_dotenv()


def _flag(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() in ("1", "true", "yes")


# how often the job sends what is waiting
CONNECTORS_DELIVER_SECONDS = int(os.getenv("CONNECTORS_DELIVER_SECONDS", "60"))
CONNECTORS_DELIVER_BATCH_SIZE = int(os.getenv("CONNECTORS_DELIVER_BATCH_SIZE", "50"))
# a response claimed by a worker that then died is taken again after this
CONNECTORS_SENDING_TIMEOUT_SECONDS = int(os.getenv("CONNECTORS_SENDING_TIMEOUT_SECONDS", "300"))
# a response is tried this many times (with backoff) before it is marked failed
CONNECTORS_MAX_ATTEMPTS = int(os.getenv("CONNECTORS_MAX_ATTEMPTS", "6"))
CONNECTORS_RETRY_BACKOFF_MAX_SECONDS = int(os.getenv("CONNECTORS_RETRY_BACKOFF_MAX_SECONDS", "3600"))
# one call to the outside system
CONNECTORS_TIMEOUT_SECONDS = float(os.getenv("CONNECTORS_TIMEOUT_SECONDS", "15"))
CONNECTORS_MAX_PER_ORGANISATION = int(os.getenv("CONNECTORS_MAX_PER_ORGANISATION", "5"))
CONNECTORS_TESTS_PER_MINUTE = int(os.getenv("CONNECTORS_TESTS_PER_MINUTE", "10"))
# TESTS ONLY: lets a connector point at http:// and at private, loopback and
# link-local addresses (a stand-in server on this machine). Never in production.
CONNECTORS_ALLOW_PRIVATE_URLS = _flag("CONNECTORS_ALLOW_PRIVATE_URLS")
