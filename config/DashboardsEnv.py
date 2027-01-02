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
