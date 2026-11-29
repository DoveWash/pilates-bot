"""Times shown to people: 12-hour clock ("6:10pm", "9:30am", "midnight").

Everything stored and compared stays 24-hour ("18:10"); only what's displayed changes.
"""
from __future__ import annotations

from datetime import date, datetime, time


def ampm(value) -> str:
    """'18:10' / '18:10:00' / time / datetime -> '6:10pm'. '00:00' -> 'midnight', '12:00' -> 'noon'.
    Anything it can't read is returned unchanged."""
    if value is None or value == "":
        return ""
    if isinstance(value, datetime):
        t = value.time()
    elif isinstance(value, time):
        t = value
    else:
        text = str(value).strip()
        try:
            parts = [int(p) for p in text.split(":")[:2]]
            t = time(parts[0], parts[1] if len(parts) > 1 else 0)
        except (ValueError, IndexError):
            return text
    if t.minute == 0 and t.hour == 0:
        return "midnight"
    if t.minute == 0 and t.hour == 12:
        return "noon"
    hour = t.hour % 12 or 12
    return f"{hour}:{t.minute:02d}{'am' if t.hour < 12 else 'pm'}"


def nice_date(value) -> str:
    """'2026-12-07' -> 'Mon 07 Dec'. Anything it can't read is returned unchanged."""
    if isinstance(value, (date, datetime)):
        return value.strftime("%a %d %b")
    try:
        return date.fromisoformat(str(value)[:10]).strftime("%a %d %b")
    except ValueError:
        return str(value or "")


def local_time(iso_utc, tz) -> str:
    """A stored UTC timestamp ('2026-11-29T05:29:48+00:00') as local time: 'Sun 29 Nov 4:29pm'."""
    try:
        dt = datetime.fromisoformat(str(iso_utc)).astimezone(tz)
    except (TypeError, ValueError):
        return str(iso_utc or "")
    return f"{dt:%a %d %b} {ampm(dt)}"
