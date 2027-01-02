import os

from dotenv import load_dotenv

load_dotenv()

# how long one chart's query may run before Postgres stops it (E3.8, T3.8.5)
DASHBOARD_QUERY_TIMEOUT_MS = int(os.getenv("DASHBOARD_QUERY_TIMEOUT_MS", "10000"))

# --- answers kept in Redis (T4.7.6) -------------------------------------------
# how long a chart's answer is kept at most; 0 keeps none
DASHBOARD_CACHE_SECONDS = int(os.getenv("DASHBOARD_CACHE_SECONDS", "300"))
# what the answers of that long may take in all, and a quarter of it per
# organisation: the same small Redis holds the queue of jobs and the rate limits
DASHBOARD_CACHE_BYTES = int(os.getenv("DASHBOARD_CACHE_BYTES", "4000000"))
# a larger answer isn't kept
DASHBOARD_CACHE_ANSWER_BYTES = int(os.getenv("DASHBOARD_CACHE_ANSWER_BYTES", "60000"))

# --- PNG and PDF files (T4.9.2) -------------------------------------------------
# on only where jobs run beside a Chromium: the worker, with requirements-worker.txt
DASHBOARD_FILES = os.getenv("DASHBOARD_FILES", "false").strip().lower() in ("1", "true", "yes", "on")
# another browser than the one Playwright installed
DASHBOARD_CHROMIUM_PATH = os.getenv("DASHBOARD_CHROMIUM_PATH", "").strip() or None
# how long one file may take
DASHBOARD_FILE_SECONDS = int(os.getenv("DASHBOARD_FILE_SECONDS", "90"))

# --- schedules and snapshots (T4.9.4) --------------------------------------------
DASHBOARD_SNAPSHOTS_SECONDS = int(os.getenv("DASHBOARD_SNAPSHOTS_SECONDS", "60"))
# after this long a run takes no further snapshot: the next one goes on
DASHBOARD_SNAPSHOTS_MAX_SECONDS = int(os.getenv("DASHBOARD_SNAPSHOTS_MAX_SECONDS", "20"))
DASHBOARD_SNAPSHOT_DAYS = int(os.getenv("DASHBOARD_SNAPSHOT_DAYS", "30"))
DASHBOARD_PURGE_SECONDS = int(os.getenv("DASHBOARD_PURGE_SECONDS", "3600"))
