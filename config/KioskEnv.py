"""Kiosk tablets (T2.10.18, T2.10.19): a device paired to one branch and one
form, answered by whoever walks up to it."""

import os

from dotenv import load_dotenv

load_dotenv()

# how long a pairing code works once made
KIOSK_PAIRING_MINUTES = int(os.getenv("KIOSK_PAIRING_MINUTES", "15"))
# pairing attempts per client IP per minute: codes are short, so guesses are few
KIOSK_PAIRS_PER_MINUTE_PER_IP = int(os.getenv("KIOSK_PAIRS_PER_MINUTE_PER_IP", "10"))
# responses one device may send per minute; answers kept while offline are
# sent at this pace when the connection is back
KIOSK_SUBMITS_PER_MINUTE = int(os.getenv("KIOSK_SUBMITS_PER_MINUTE", "30"))
# form loads one device may make per minute (one after each response)
KIOSK_LOADS_PER_MINUTE = int(os.getenv("KIOSK_LOADS_PER_MINUTE", "60"))
# an answer kept offline longer than this is refused when it finally arrives
KIOSK_OFFLINE_MAX_DAYS = int(os.getenv("KIOSK_OFFLINE_MAX_DAYS", "7"))
