import os
import hashlib
import requests
from datetime import datetime, timedelta, time as dtime
from zoneinfo import ZoneInfo
from icalendar import Calendar
import recurring_ical_events

TZ = ZoneInfo("America/Denver")
# Tried in order; the first one that works is used
MODELS = [
    "gemini-3.5-flash",
    "gemini-3-flash-preview",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
]
LEAD = timedelta(minutes=15)      # how long before an event the alert arrives
HORIZON = timedelta(hours=24)     # how far ahead each run schedules event alerts
MAX_EVENTS = 40                   # safety cap per run
BRIEFING_AT = (7, 0)              # daily briefing, Mountain time
PREVIEW_AT = (20, 0)              # tomorrow preview, Mountain time
# "schedule" (normal), "briefing-now" or "preview-now" (manual tests)
MODE = os.environ.get("MODE", "schedule")
now = datetime.now(TZ)

# One calendar link per line. Falls back to the old single-link secret.
raw_urls = os.environ.get("ICS_URLS") or os.environ.get("ICS_URL", "")
urls = [u.strip() for u in raw_urls.splitlines() if u.strip()]

cals = []
for i, url in enumerate(urls, 1):
    try:
        resp = requests.get(url, timeout=30)
        resp.raise_for_status()
        cals.append(Calendar.from_ical(resp.content))
    except Exception as err:
        # Print only the error type, never the link itself
        print(f"Calendar {i} failed to load: {type(err).__name__}")
print(f"Loaded {len(cals)} of {len(urls)} calendars")
if not cals:
    raise SystemExit("No calendars could be loaded")


def events_between(start, end):
    seen = set()
    out = []
    for cal in cals:
        for e in recurring_ical_events.of(cal).between(start, end):
            s = e.decoded("DTSTART")
            if not isinstance(s, datetime):  # skip all-day events
                continue
            end_time = e.decoded("DTEND") if e.get("DTEND") else s
            item = (
                s.astimezone(TZ),
                end_time.astimezone(TZ),
                str(e.get("SUMMARY", "Untitled")),
                str(e.get("LOCATION", "")),
                str(e.get("UID", "")),
            )
            key = (item[0], item[1], item[2])
            if key in seen:  # skip duplicates across calendars
                continue
            seen.add(key)
            out.append(item)
    return sorted(out)


def publish(title, body, delay_ts=None, seq=None):
    payload = {
        "topic": os.environ["NTFY_TOPIC"],
        "title": title,
        "message": body,
        "priority": 4,
    }
    if delay_ts is not None:
        payload["delay"] = str(int(delay_ts))
    if seq:
        payload["sequence_id"] = seq
    r = requests.post("https://ntfy.sh/", json=payload, timeout=30)
    if r.status_code != 200:
        print("ntfy publish failed with status", r.status_code)
    return r.status_code == 200


def list_available_models(key):
    try:
        r = requests.get(
            "https://generativelanguage.googleapis.com/v1beta/models?pageSize=100",
