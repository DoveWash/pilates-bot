"""Booking actions shared by the admin UI and the friends' portal."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .timefmt import ampm

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
BAD = ("gave_up", "login_failed", "error", "failed", "not_found", "not_open")
# A "Book now" is a one-shot try: nothing retries it later (the nightly run only books the day that
# opens that night), so never say "will retry" in its reply.
NOW_TEXT = {"not_open": "Couldn't book", "failed": "Couldn't book", "gave_up": "Couldn't book",
            "booked": "Booked", "already_booked": "Already booked", "waitlisted": "On the waitlist",
            "skipped": "Skipped", "login_failed": "Studio login failed", "not_found": "Class not found",
            "error": "Couldn't reach the studio"}


@dataclass
class BookReply:
    ok: bool
    message: str
    rule_id: int


def first_weekly_date(engine, weekday: int) -> date:
    """The first date a new weekly booking will actually book: the next one whose booking hasn't opened yet
    (anything sooner has already had its booking night)."""
    d = engine.opening_date() + timedelta(days=1)
    return d + timedelta(days=(weekday - d.weekday()) % 7)


def book_class(db, engine, settings, *, member_ids: list[int], site_id: str, session_id: str, d: date,
               name: str, start: str, weekly: bool, notify: bool = True) -> BookReply:
    """Put these people on this class (just this date, or every week), and book it now if it's open.

    Joins an existing booking for the same class instead of duplicating it, and only ever books
    the people passed in - not everyone else already on that class.
    """
    od = "" if weekly else d.isoformat()
    # Join an active booking for the same class. A paused one is left alone (it may be the admin's,
    # paused on purpose), so this gets a booking of its own instead of switching that one back on.
    existing = db.find_rule(site_id=site_id, on_date=od, session_id=session_id, weekday=d.weekday(),
                            start_time=start, session_name=name, enabled_only=True)
    if existing:
        rule_id = existing["id"]
        db.add_rule_members(rule_id, member_ids)
    else:
        label = f"{WEEKDAYS[d.weekday()]} {name} {start}" + ("" if weekly else d.strftime(" (%d %b)"))
        site_short = db.site_names().get(site_id, "")
        rule_id = db.save_rule(None, member_ids, label=f"{label} - {site_short}" if site_short else label,
                               site_id=site_id, weekday=d.weekday(), start_time=start, session_name=name,
                               instructor="", session_id=session_id, enabled=1, on_date=od)

    who = ", ".join(m["name"] for m in db.members() if m["id"] in member_ids)
    if d <= engine.opening_date():
        _, outcomes = engine.run([d], "manual", notify=notify, rule_ids={rule_id}, member_ids=set(member_ids))
        results = "; ".join(f"{o.member_name}: {NOW_TEXT.get(o.status, o.status)}"
                            + (f" ({o.message})" if o.status != "booked" and o.message else "")
                            for o in outcomes) or "nothing to do (already handled)"
        extra = " Booking every week from now on." if weekly else ""
        bad = any(o.status in BAD for o in outcomes)
        return BookReply(not bad, f"{name} {d:%a %d %b} {ampm(start)}: {results}.{extra}", rule_id)
    first = first_weekly_date(engine, d.weekday()) if weekly else d
    opens = first - timedelta(days=settings.days_ahead)
    when = f"at {ampm(settings.run_at)} on {opens:%a %d %b}, when booking opens"
    msg = (f"{name} {ampm(start)} booked for {who} every week. The first one ({first:%a %d %b}) will be booked {when}."
           if weekly else f"{name} {ampm(start)} on {d:%a %d %b} will be booked for {who} {when}.")
    return BookReply(True, msg, rule_id)


def booking_run_at(settings, opens: date) -> datetime:
    """When the booking run for classes that open on `opens` happens."""
    tz = ZoneInfo(settings.timezone)
    h, m, *rest = (int(p) for p in settings.run_at.split(":"))
    return datetime(opens.year, opens.month, opens.day, h, m, rest[0] if rest else 0, tzinfo=tz)


def booking_run_passed(settings, opens: date, now: datetime | None = None) -> bool:
    """Has the booking run for classes that open on `opens` already happened?"""
    now = now or datetime.now(ZoneInfo(settings.timezone))
    return now.timestamp() >= booking_run_at(settings, opens).timestamp()


def added_after(rule, run: datetime) -> bool:
    """Was this booking set up after that run? (Then the run never had a chance to book it.)"""
    created = rule["created_at"] if "created_at" in rule.keys() else ""
    try:
        return bool(created) and datetime.fromisoformat(created).timestamp() > run.timestamp()
    except ValueError:
        return False


def upcoming_rows(db, settings, today: date, days: int = 21, member_ids: set[int] | None = None,
                  now: datetime | None = None) -> list[dict]:
    """Every (date, rule, person) coming up from the booking rules, with its status and skip flag.

    "miss" is the recorded reason nothing was booked (no class at that time, login failed, studio down).
    "late" means the booking was set up after that day's booking night, so nothing tried it (it can be
    booked now by hand). "missed" means the night passed with no record: the person was paused, or the
    run happened before reasons were recorded."""
    span = [today + timedelta(days=i) for i in range(days)]
    end = span[-1].isoformat()
    attempts = {(a["member_id"], a["rule_id"], a["session_date"]): a
                for a in db.attempts_between(today.isoformat(), end)}
    skips = db.skips_between(today.isoformat(), end)
    misses = db.misses_between(today.isoformat(), end)
    members = {m["id"]: m for m in db.members(enabled_only=True)}
    rows = []
    for rule in db.rules():
        if not rule["enabled"] or (rule["weekday"] is None and not rule["on_date"]):
            continue
        for mid in sorted(db.rule_member_ids(rule["id"])):
            if mid not in members or (member_ids is not None and mid not in member_ids):
                continue
            for d in span:
                if rule["on_date"] and d.isoformat() != rule["on_date"]:
                    continue
                if not rule["on_date"] and d.weekday() != rule["weekday"]:
                    continue
                key = (mid, rule["id"], d.isoformat())
                opens = d - timedelta(days=settings.days_ahead)
                attempt, skipped = attempts.get(key), key in skips
                miss = None if attempt or skipped else misses.get(key)
                passed = not attempt and not skipped and not miss and booking_run_passed(settings, opens, now)
                late = passed and added_after(rule, booking_run_at(settings, opens))
                rows.append({"date": d, "rule": rule, "member": members[mid],
                             "attempt": attempt, "skipped": skipped, "opens": opens, "miss": miss,
                             "late": late, "missed": passed and not late})
    rows.sort(key=lambda r: (r["date"], r["rule"]["start_time"], r["member"]["name"]))
    return rows
