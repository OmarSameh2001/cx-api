"""Data from outside for dashboards (E4.6)."""

import os

from dotenv import load_dotenv

load_dotenv()

DATASETS_MAX_PER_ORGANISATION = int(os.getenv("DATASETS_MAX_PER_ORGANISATION", "50"))
DATASETS_MAX_ROWS = int(os.getenv("DATASETS_MAX_ROWS", "20000"))
# signing in to an outside database; a chart's query has DASHBOARD_QUERY_TIMEOUT_MS
DATASETS_CONNECT_TIMEOUT_SECONDS = int(os.getenv("DATASETS_CONNECT_TIMEOUT_SECONDS", "5"))
# how often one person may have a file, a URL or a database read
DATASETS_READS_PER_MINUTE = int(os.getenv("DATASETS_READS_PER_MINUTE", "10"))
