"""Data retention (T2.10.24): the daily job that deletes or anonymises
responses older than their organisation's retention period."""

import os

from dotenv import load_dotenv

load_dotenv()

# how often the job runs
RETENTION_APPLY_SECONDS = int(os.getenv("RETENTION_APPLY_SECONDS", "86400"))
# responses handled per transaction, so one run never holds a long lock
RETENTION_BATCH_SIZE = int(os.getenv("RETENTION_BATCH_SIZE", "500"))
# batches per organisation per run; what is left waits for the next run
RETENTION_MAX_BATCHES = int(os.getenv("RETENTION_MAX_BATCHES", "40"))
