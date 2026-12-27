import os

from dotenv import load_dotenv

load_dotenv()

# how long one chart's query may run before Postgres stops it (E3.8, T3.8.5)
DASHBOARD_QUERY_TIMEOUT_MS = int(os.getenv("DASHBOARD_QUERY_TIMEOUT_MS", "10000"))
