"""What goes to the log (stderr).

loguru by default prints the value of every variable next to each line of a
traceback: tokens, passwords, what a respondent wrote. Here it never does, unless
LOG_LOCAL_VARIABLES=true on a developer's machine; production ignores that.
"""

import os
import sys

from dotenv import load_dotenv
from loguru import logger

from config import AuthEnv

load_dotenv()

LOG_LOCAL_VARIABLES = (
    os.getenv("LOG_LOCAL_VARIABLES", "false").strip().lower() in ("1", "true", "yes", "on")
    and not AuthEnv.IS_PRODUCTION
)

try:
    logger.remove(0)  # loguru's own, which prints them
except ValueError:
    pass  # taken out already
logger.add(sys.stderr, diagnose=LOG_LOCAL_VARIABLES)
