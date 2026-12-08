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
            headers={"x-goog-api-key": key},
            timeout=30,
        )
        names = [
            m["name"]
            for m in r.json().get("models", [])
            if "generateContent" in m.get("supportedGenerationMethods", [])
        ]
        print("Models your key can use:", ", ".join(names))
    except Exception as err:
        print("Could not list models:", err)


def ask_gemini(event_text, when):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return ""
    prompt = (
        f"You are a concise personal calendar assistant. Below are my events for {when} "
        "(all times are Mountain time). In under 60 words of plain text (no markdown), "
        "point out anything worth my attention: overlapping events, tight gaps between "
        "events, an early start, events that probably need preparation, or a very busy "
        "stretch. If nothing stands out, say it looks manageable.\n\n" + event_text
    )
    for model in MODELS:
        try:
            r = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                json={"contents": [{"parts": [{"text": prompt}]}]},
                timeout=60,
            )
            r.raise_for_status()
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
            print("Gemini worked with model:", model)
            return text
        except Exception as err:
            print(f"Model {model} failed:", type(err).__name__)
    list_available_models(key)
    return ""


def day_bounds(day):
    start = datetime.combine(day, dtime.min, tzinfo=TZ)
    end = datetime.combine(day + timedelta(days=1), dtime.min, tzinfo=TZ)
    return start, end


def next_time(hm):
    """The next occurrence of this local clock time (at least 60 seconds away)."""
    t = datetime.combine(now.date(), dtime(*hm), tzinfo=TZ)
    if t <= now + timedelta(seconds=60):
        t = datetime.combine(now.date() + timedelta(days=1), dtime(*hm), tzinfo=TZ)
    return t


def send_summary(title, day, when_text, deliver_at=None, seq=None):
    start, end = day_bounds(day)
    evs = events_between(start, end)
    if not evs:
        body = "Nothing scheduled."
    else:
        lines, warnings, detail = [], [], []
        for i, (s, e, name, loc, _uid) in enumerate(evs):
            lines.append(f"{s:%I:%M %p} {name}")
            detail.append(
                f"{s:%a %I:%M %p} to {e:%I:%M %p}: {name}" + (f" (at {loc})" if loc else "")
            )
            if i and s < evs[i - 1][1]:
                warnings.append(f"CONFLICT: {name} overlaps {evs[i - 1][2]}")
        body = "\n".join(lines + warnings)
        insight = ask_gemini("\n".join(detail), when_text)
        if insight:
            body += "\n\n" + insight
        body += f"\n(times in {evs[0][0]:%Z})"
    ts = deliver_at.timestamp() if deliver_at else None
    return publish(title, body, delay_ts=ts, seq=seq)


if MODE == "briefing-now":
    day = now.date()
    send_summary(f"Today, {day:%a %b %d}", day, f"today ({day:%A})")

elif MODE == "preview-now":
    day = now.date() + timedelta(days=1)
    send_summary(f"Tomorrow, {day:%a %b %d}", day, f"tomorrow ({day:%A})")

else:
    # 1) Timed alert for every event in the next 24 hours.
    #    Same event = same sequence ID, so later runs update instead of duplicating.
    scheduled = skipped = 0
    for s, e, title, loc, uid in events_between(now, now + HORIZON)[:MAX_EVENTS]:
        deliver_at = s - LEAD
        if deliver_at <= now + timedelta(seconds=30):
            skipped += 1  # alert time already passed (or too close)
            continue
        raw_id = f"{uid}|{s.date().isoformat()}|{title}"
        seq = "ev" + hashlib.sha1(raw_id.encode("utf-8")).hexdigest()[:20]
        ok = publish(
            f"Soon: {title}",
            f"{s:%I:%M %p %Z}" + (f" @ {loc}" if loc else ""),
            delay_ts=deliver_at.timestamp(),
            seq=seq,
        )
        scheduled += 1 if ok else 0
    print(f"Scheduled {scheduled} event alert(s); skipped {skipped} already-passed")

    # 2) Next morning briefing, delivered at BRIEFING_AT.
    b = next_time(BRIEFING_AT)
    ok1 = send_summary(
        f"Today, {b.date():%a %b %d}", b.date(), f"today ({b.date():%A})",
        deliver_at=b, seq=f"briefing-{b.date().isoformat()}",
    )

    # 3) Next evening preview of tomorrow, delivered at PREVIEW_AT.
    p = next_time(PREVIEW_AT)
    pday = p.date() + timedelta(days=1)
    ok2 = send_summary(
        f"Tomorrow, {pday:%a %b %d}", pday, f"tomorrow ({pday:%A})",
        deliver_at=p, seq=f"preview-{p.date().isoformat()}",
    )
    print(f"Briefing scheduled: {ok1}; preview scheduled: {ok2}")
