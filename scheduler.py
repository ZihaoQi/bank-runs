"""
scheduler.py — Market-aware email fetch scheduler
==================================================

Bank runs arrive in a predictable daily pattern:

  PRE-OPEN    06:30–08:30   Every 10 min  ← most runs land here
  OPEN        08:30–10:00   Every 15 min  ← stragglers / updates
  MID-MORNING 10:00–12:00   Every 30 min  ← occasional updates
  AFTERNOON   12:00–17:00   Every 60 min  ← very rare, just in case
  EVENING/NIGHT  off                       ← no new runs expected

Adjust TIMEZONE and window times below for your market (default: London/NY).

Usage:
    pip install schedule requests pytz
    python scheduler.py
"""

import time
import logging
import requests
from datetime import datetime
import pytz

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [SCHEDULER] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────
API_BASE = "http://localhost:5050/api"
TIMEZONE = "Europe/London"           # Change to "America/New_York" etc.
PRIMARY_LLM = None                   # None = use .env setting; or "claude"/"gpt"/"gemini"

# Time windows (local time, 24h format)
SCHEDULE = [
    # (window_start_hour, window_end_hour, interval_minutes, lookback_hours, label)
    (6,  8,   10,  2,  "PRE-OPEN"),       # 06:00–08:00 every 10 min
    (8,  10,  15,  1,  "OPEN"),           # 08:00–10:00 every 15 min
    (10, 12,  30,  1,  "MID-MORNING"),    # 10:00–12:00 every 30 min
    (12, 17,  60,  2,  "AFTERNOON"),      # 12:00–17:00 every 60 min
]

# ── State ────────────────────────────────────────────────────
last_fetch_time: datetime = None
last_fetch_window: str = None

# ── Helpers ──────────────────────────────────────────────────

def local_now() -> datetime:
    tz = pytz.timezone(TIMEZONE)
    return datetime.now(tz)

def is_weekday() -> bool:
    return local_now().weekday() < 5      # Mon=0 … Fri=4

def current_window():
    """
    Return (interval_minutes, lookback_hours, label) for the current time,
    or None if we're outside all defined windows.
    """
    if not is_weekday():
        return None
    hour = local_now().hour
    for start, end, interval, lookback, label in SCHEDULE:
        if start <= hour < end:
            return interval, lookback, label
    return None

def do_fetch(lookback_hours: int, label: str):
    global last_fetch_time, last_fetch_window

    logger.info("[%s] Triggering fetch — last %dh", label, lookback_hours)
    try:
        payload = {"since_hours": lookback_hours}
        if PRIMARY_LLM:
            payload["llm"] = PRIMARY_LLM

        resp = requests.post(f"{API_BASE}/fetch-emails", json=payload, timeout=120)
        resp.raise_for_status()
        last_fetch_time   = local_now()
        last_fetch_window = label
        logger.info("[%s] Fetch complete ✓", label)
    except requests.exceptions.ConnectionError:
        logger.warning("Backend not reachable — is backend.py running?")
    except Exception as e:
        logger.error("Fetch failed: %s", e)


# ── Main loop ────────────────────────────────────────────────

def main():
    logger.info("Scheduler started — timezone: %s", TIMEZONE)
    logger.info("Schedule:")
    for start, end, interval, lookback, label in SCHEDULE:
        logger.info("  %02d:00–%02d:00  every %d min  lookback=%dh  [%s]",
                    start, end, interval, lookback, label)

    # Run once immediately on startup
    win = current_window()
    if win:
        do_fetch(win[1], win[0] if isinstance(win[0], str) else win[2])
    else:
        logger.info("Outside market windows — waiting for first window")

    # Track when we last fired per window
    last_fired: dict = {}

    while True:
        time.sleep(60)          # tick every minute

        if not is_weekday():
            continue

        win = current_window()
        if not win:
            continue

        interval_mins, lookback_hours, label = win
        now = local_now()
        last = last_fired.get(label)

        if last is None or (now - last).total_seconds() >= interval_mins * 60:
            do_fetch(lookback_hours, label)
            last_fired[label] = now

            # Print a status summary
            logger.info(
                "Status — window: %s | next fetch in ~%d min | LLM: %s",
                label,
                interval_mins,
                PRIMARY_LLM or "auto (from .env)",
            )


if __name__ == "__main__":
    main()
