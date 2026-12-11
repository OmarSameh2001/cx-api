"""Custom domains for respondent pages (T2.10.17), added to the cx-front
project on Vercel. Unset, organisations can't add domains."""

import os
from urllib.parse import urlparse

from dotenv import load_dotenv

load_dotenv()

# a Vercel access token that may change the cx-front project's domains
VERCEL_API_TOKEN = os.getenv("VERCEL_API_TOKEN", "")
# the cx-front project's id (Project Settings → General)
VERCEL_PROJECT_ID = os.getenv("VERCEL_PROJECT_ID", "")
# the team the project belongs to, when it isn't a personal account's
VERCEL_TEAM_ID = os.getenv("VERCEL_TEAM_ID", "")
VERCEL_TIMEOUT_SECONDS = float(os.getenv("VERCEL_TIMEOUT_SECONDS", "10"))
# Vercel's API; e2e/e210-extras-curl.sh points it at a stand-in (e2e/mock-vercel.mjs)
VERCEL_API_URL = os.getenv("VERCEL_API_URL", "https://api.vercel.com").rstrip("/")

# how many domains one organisation may add
MAX_DOMAINS_PER_ORGANISATION = int(os.getenv("MAX_CUSTOM_DOMAINS_PER_ORGANISATION", "5"))

# the app's own hosts, never an organisation's: cx-front's (APP_URL) and any
# others it is served on (comma-separated)
_app_url = os.getenv("APP_URL", "http://localhost:3000")
APP_HOSTS = {
    h.strip().lower()
    for h in [urlparse(_app_url).hostname or "", *os.getenv("APP_HOSTS", "").split(",")]
    if h.strip()
}
