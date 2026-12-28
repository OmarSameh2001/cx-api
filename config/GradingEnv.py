import os
import tempfile
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


# --- the model (common/services/text_scoring/embeddings.py) --------------------
GRADING_MODEL_ENABLED = os.getenv("GRADING_MODEL_ENABLED", "true").strip().lower() == "true"
# where its files (about 130 MB) are kept; /tmp is the only writable place on Vercel
GRADING_MODEL_DIR = os.getenv("GRADING_MODEL_DIR") or str(Path(tempfile.gettempdir()) / "cx-grading-model")
# how long a submit waits for the model to load; after that the answer waits
# for a grader, or for the retry job once the model is there
GRADING_MODEL_WAIT_SECONDS = float(os.getenv("GRADING_MODEL_WAIT_SECONDS", "20"))
# how long after the API or a worker process starts the model begins to load, so
# that the first requests come first; negative: only once an answer needs it
GRADING_MODEL_PRELOAD_DELAY_SECONDS = float(os.getenv("GRADING_MODEL_PRELOAD_DELAY_SECONDS", "5"))
# after a failed load, how long before it is tried again
GRADING_MODEL_RETRY_SECONDS = float(os.getenv("GRADING_MODEL_RETRY_SECONDS", "60"))
GRADING_MODEL_THREADS = int(os.getenv("GRADING_MODEL_THREADS", "1"))

# --- answers that contradict the reference (modules/submissions/text_grading.py) ---
# what happens to one: "cap" its share of the marks, send it to a grader
# ("review"), or "off". These are the system's defaults; see policy_for.
GRADING_NUMBER_MISMATCH = os.getenv("GRADING_NUMBER_MISMATCH", "cap").strip().lower()
GRADING_NEGATION_MISMATCH = os.getenv("GRADING_NEGATION_MISMATCH", "cap").strip().lower()
GRADING_MISMATCH_CAP = float(os.getenv("GRADING_MISMATCH_CAP", "0.3"))

# --- answers the model couldn't be reached for ---------------------------------
# how often they are graded again, how many at a time, and for how many days
GRADING_RETRY_SECONDS = int(os.getenv("GRADING_RETRY_SECONDS", "300"))
GRADING_RETRY_BATCH_SIZE = int(os.getenv("GRADING_RETRY_BATCH_SIZE", "50"))
GRADING_RETRY_DAYS = int(os.getenv("GRADING_RETRY_DAYS", "7"))

# --- AI grading suggestions (modules/ai/grading/suggestions, T2.10.25) ----------
# requests per grader per minute: each one costs model usage
AI_GRADING_SUGGESTIONS_PER_MINUTE = int(os.getenv("AI_GRADING_SUGGESTIONS_PER_MINUTE", "10"))
# questions in one request
AI_GRADING_MAX_QUESTIONS = int(os.getenv("AI_GRADING_MAX_QUESTIONS", "20"))
# uploads sent in one request, and the biggest one read (images, PDFs, text)
AI_GRADING_MAX_FILES = int(os.getenv("AI_GRADING_MAX_FILES", "10"))
AI_GRADING_MAX_FILE_MB = float(os.getenv("AI_GRADING_MAX_FILE_MB", "5"))
# characters of a written answer or a text file sent
AI_GRADING_MAX_TEXT_CHARS = int(os.getenv("AI_GRADING_MAX_TEXT_CHARS", "20000"))
