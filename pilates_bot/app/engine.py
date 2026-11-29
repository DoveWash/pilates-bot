"""The booking engine: match rules against the live timetable and book, once per class."""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from .config import Settings
from .crypto import Vault
from .db import DB, TERMINAL
from .hapana import Auth, HapanaClient, HapanaError
from .timefmt import ampm

log = logging.getLogger(__name__)


@dataclass
class Outcome:
    member_id: int
    member_name: str
    status: str  # booked | already_booked | skipped | failed | not_open | gave_up | login_failed | not_found | error
    message: str = ""
    session_name: str = ""
    session_date: str = ""
    start_time: str = ""
    instructor: str = ""
    site_name: str = ""


# ----------------------------------------------------------------- parsing helpers
def parse_date(value) -> date | None:
    """Accepts '2026-11-21', '2026-11-21T00:00:00', '2026-11-21 06:00:00' or '21/11/2026'."""
    head = str(value or "").strip().split("T")[0].split(" ")[0]
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(head, fmt).date()
        except ValueError:
            continue
    return None


def norm_time(value) -> str:
    """'18:00:00' / '18:00' / '6:00 PM' / '6:00pm' -> '18:00'."""
    if not value:
        return ""
    s = str(value).strip().upper().replace(".", ":")
    for fmt in ("%H:%M:%S", "%H:%M", "%I:%M %p", "%I:%M%p", "%I:%M:%S %p"):
        try:
            return datetime.strptime(s, fmt).strftime("%H:%M")
        except ValueError:
            continue
    return s[:5]


def norm(text) -> str:
    return " ".join(str(text or "").lower().split())


def instructor_of(session: dict) -> str:
    data = session.get("instructorData")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return str(data[0].get("instructorName") or "")
    return ""


def enrich(session: dict, site_id: str) -> dict:
    session["_site_id"] = site_id
    session["_date"] = parse_date(session.get("sessionDate"))
    session["_start"] = norm_time(session.get("startTime"))
    session["_instructor"] = instructor_of(session)
    return session


def on_date(rule) -> str:
    """One-off rules book a single date; weekly rules return ''."""
    return rule["on_date"] if "on_date" in rule.keys() else ""


def rule_dates(rule, dates) -> list[date]:
    """The dates (out of `dates`) this rule would book."""
    out = []
    for d in dates:
        if on_date(rule) and d.isoformat() != on_date(rule):
            continue
        if rule["weekday"] is None or d.weekday() == rule["weekday"]:
            out.append(d)
    return out


def matches(rule, s: dict) -> bool:
    d = s.get("_date")
    if d is None or s.get("_site_id") != rule["site_id"]:
        return False
    if on_date(rule) and d.isoformat() != on_date(rule):
        return False
    if rule["weekday"] is not None and d.weekday() != rule["weekday"]:
        return False
    if rule["session_id"] and s.get("sessionID") == rule["session_id"]:
        return True
    # Otherwise match on name + start time (+ instructor if set) so it survives id changes.
    if not rule["session_name"] or not rule["start_time"]:
        return False
    if norm(s.get("sessionName")) != norm(rule["session_name"]):
        return False
    if s.get("_start") != norm_time(rule["start_time"]):
        return False
    if rule["instructor"] and norm(s.get("_instructor")) != norm(rule["instructor"]):
        return False
    return True


def booking_state(s: dict) -> str:
    """What the studio says about *this person* and the class (its bookingStatus field):
    '' (not booked), 'booked', 'waitlisted', 'cancelled', 'ineligible' or 'unknown'.

    Seen on the live timetable: 'booked' and 'ineligible' (the person's pack or membership
    doesn't cover that class). Anything else is matched loosely."""
    raw = norm(s.get("bookingStatus"))
    if not raw:
        return ""
    if "inelig" in raw or "not eligible" in raw:
        return "ineligible"
    if "cancel" in raw:
        return "cancelled"
    if "wait" in raw:
        return "waitlisted"
    if "book" in raw or raw in ("attended", "confirmed", "reserved", "checked in", "checked-in", "checkedin",
                                "completed", "no show", "noshow"):
        return "booked"
    return "unknown"


def class_full(s: dict) -> bool:
    return "wait" in norm(s.get("sessionStatus")) or "full" in norm(s.get("sessionStatus"))


def closed_reason(s: dict) -> str:
    """Why a class can't be booked right now, in plain words ('' if it's open)."""
    status = norm(s.get("sessionStatus"))
    if status == "open":
        return ""
    if class_full(s):
        return "Class is full (waitlist only)"
    return f"Class isn't open for booking (the studio says '{status or 'unknown'}')"


INELIGIBLE_MSG = "The studio says you can't book this class (your pack or membership may not cover it)"


def _credits_left(pack: dict) -> float:
    try:
        return float(pack.get("creditsRemaining") or 0)
    except (TypeError, ValueError):
        return 0.0


def usable_packs(credits: list[dict], required) -> list[dict]:
    """Same choice the website makes at checkout: packs with enough credits left,
    memberships first (by name), then class packs that expire soonest."""
    try:
        need = float(required) if required not in (None, "") else 1.0
    except (TypeError, ValueError):
        need = 1.0
    ok = [c for c in credits if isinstance(c, dict) and c.get("packageSubscriptionID") and _credits_left(c) >= need]
    memberships = sorted((c for c in ok if c.get("packageType") == "membership"),
                         key=lambda c: str(c.get("packageName") or ""))
    packs = sorted((c for c in ok if c.get("packageType") != "membership"),
                   key=lambda c: str(c.get("expiryDate") or "9999"))
    return memberships + packs


def describe_pack(pack: dict) -> str:
    left = _credits_left(pack)
    credits = "unlimited" if left >= 1000 else f"{left:g} credits left"
    expiry = f", expires {str(pack['expiryDate'])[:10]}" if pack.get("expiryDate") else ""
    return f"{pack.get('packageName') or 'pack'} ({credits}{expiry})"


class RunLog:
    def __init__(self):
        self.lines: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, msg: str, *args):
        text = msg % args if args else msg
        log.info(text)
        with self._lock:
            self.lines.append(datetime.now().strftime("%H:%M:%S.%f")[:-3] + "  " + text)

    def text(self) -> str:
        return "\n".join(self.lines)


# ----------------------------------------------------------------------- engine
class Engine:
    def __init__(self, db: DB, vault: Vault, settings: Settings, notifier,
                 client_factory: Callable[[], HapanaClient] | None = None):
        self.db = db
        self.vault = vault
        self.settings = settings
        self.notifier = notifier
        self.client_factory = client_factory or (lambda: HapanaClient(settings.widget_id))
        self.tz = ZoneInfo(settings.timezone)
        self._run_lock = threading.Lock()
        # Logged-in sessions, reused so the UI doesn't log in on every click.
        self._sessions: dict[int, tuple[str, float, HapanaClient, Auth]] = {}
        self._sessions_lock = threading.Lock()
        self._timetables: dict[tuple, tuple[float, list[dict]]] = {}

    LOGIN_TTL = 30 * 60      # reuse a login for up to 30 minutes
    TIMETABLE_TTL = 60       # reuse a downloaded timetable for a minute

    def today(self) -> date:
        return datetime.now(self.tz).date()

    def opening_date(self, on: date | None = None) -> date:
        return (on or self.today()) + timedelta(days=self.settings.days_ahead)

    # -- login ------------------------------------------------------------
    def _login(self, member, fresh: bool = False) -> tuple[HapanaClient, Auth]:
        """A logged-in client for this person, reused while it's recent. fresh=True forces a new login."""
        key = f"{member['email']}|{member['password_enc']}"  # a changed email/password invalidates it
        now = time.monotonic()
        with self._sessions_lock:
            cached = self._sessions.get(member["id"])
        if cached and not fresh and cached[0] == key and now - cached[1] < self.LOGIN_TTL:
            return cached[2], cached[3]
        client = self.client_factory()
        auth = client.login(member["email"], self.vault.decrypt(member["password_enc"]))
        with self._sessions_lock:
            self._sessions[member["id"]] = (key, now, client, auth)
        return client, auth

    def _with_login(self, member, call):
        """Run call(client, auth); if the reused login was rejected, log in again and retry once."""
        client, auth = self._login(member)
        try:
            return call(client, auth)
        except HapanaError as exc:
            if not exc.is_auth:
                raise
            client, auth = self._login(member, fresh=True)
            return call(client, auth)

    def forget_login(self, member_id: int):
        with self._sessions_lock:
            self._sessions.pop(member_id, None)

    def test_login(self, member) -> str:
        _, auth = self._login(member, fresh=True)
        return f"Login OK (client id {auth.client_id})"

    def check_credentials(self, email: str, password: str) -> Auth:
        """Log in with details that aren't saved yet (a friend joining). Raises HapanaError if wrong."""
        return self.client_factory().login(email, password)

    def find_packs(self, member) -> list[dict]:
        return self._with_login(member, lambda c, a: c.client_packages(a))

    def prepare(self):
        """Fresh logins just before the booking window so the booking itself is instant."""
        members = self.db.members_with_rules()

        def go(m):
            try:
                self._login(m, fresh=True)
            except Exception as exc:  # noqa: BLE001 - retried at run time anyway
                log.warning("Pre-login failed for %s: %s", m["name"], exc)

        with ThreadPoolExecutor(max_workers=max(1, len(members))) as pool:
            list(pool.map(go, members))

    def timetable(self, member, site_id: str, start: date, end: date) -> list[dict]:
        key = (member["id"], site_id, start, end)
        hit = self._timetables.get(key)
        if hit and time.monotonic() - hit[0] < self.TIMETABLE_TTL:
            return [dict(s) for s in hit[1]]
        sessions = [enrich(s, site_id) for s in
                    self._with_login(member, lambda c, a: c.list_sessions(a, site_id, start, end))]
        self._timetables[key] = (time.monotonic(), sessions)
        return [dict(s) for s in sessions]

    def clear_timetable_cache(self):
        self._timetables.clear()

    # -- run --------------------------------------------------------------
    def run(self, dates: list[date], kind: str = "scheduled", notify: bool = True,
            rule_ids: set[int] | None = None,
            member_ids: set[int] | None = None) -> tuple[int, list[Outcome]]:
        """Book matching classes on `dates`. rule_ids / member_ids limit the run to those rules and
        people (used by 'book now', so booking a friend doesn't also act for others on the same class)."""
        with self._run_lock:
            run_id = self.db.start_run(kind)
            rlog = RunLog()
            outcomes: list[Outcome] = []
            try:
                rlog("%s run for %s", kind, ", ".join(d.isoformat() for d in dates))
                members = self.db.members_with_rules()
                if rule_ids is not None:
                    wanted = {mid for rid in rule_ids for mid in self.db.rule_member_ids(rid)}
                    members = [m for m in members if m["id"] in wanted]
                if member_ids is not None:
                    members = [m for m in members if m["id"] in member_ids]
                if not members:
                    rlog("No enabled members with enabled rules - nothing to do")
                with ThreadPoolExecutor(max_workers=max(1, len(members))) as pool:
                    for result in pool.map(lambda m: self._run_member(m, dates, rlog, rule_ids), members):
                        outcomes.extend(result)
            except Exception as exc:  # noqa: BLE001 - never let a run die silently
                log.exception("Run crashed")
                rlog("RUN CRASHED: %r", exc)
                outcomes.append(Outcome(0, "Pilates Bot", "error", f"Run crashed: {exc}"))
            finally:
                self.clear_timetable_cache()  # booking statuses changed - next page view refetches
                counts: dict[str, int] = {}
                for o in outcomes:
                    counts[o.status] = counts.get(o.status, 0) + 1
                summary = ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "nothing to do"
                rlog("Summary: %s", summary)
                self.db.finish_run(run_id, summary, rlog.text())
            if notify:
                try:
                    self.notifier.run_report(outcomes, kind)
                except Exception:  # noqa: BLE001
                    log.exception("Notifier failed")
            return run_id, outcomes

    def _run_member(self, m, dates: list[date], rlog: RunLog, rule_ids: set[int] | None = None) -> list[Outcome]:
        name = m["name"]
        day_strings = {d.isoformat() for d in dates}
        rules = [r for r in self.db.rules_for_member(m["id"])
                 if (rule_ids is None or r["id"] in rule_ids)
                 and (not on_date(r) or on_date(r) in day_strings)]
        if not rules:
            return []

        def miss(status: str, message: str):
            for rule in rules:
                for d in rule_dates(rule, dates):
                    self.db.save_miss(m["id"], rule["id"], d.isoformat(), status, message)

        try:
            client, auth = self._login(m)
        except (HapanaError, ValueError) as exc:
            rlog("[%s] login failed: %s", name, exc)
            miss("login_failed", str(exc))
            return [Outcome(m["id"], name, "login_failed", str(exc))]

        start, end = min(dates), max(dates)
        sessions: list[dict] = []
        for site_id in sorted({r["site_id"] for r in rules}):
            try:
                try:
                    raw = client.list_sessions(auth, site_id, start, end)
                except HapanaError as exc:
                    if not exc.is_auth:
                        raise
                    rlog("[%s] login expired, logging in again", name)
                    client, auth = self._login(m, fresh=True)
                    raw = client.list_sessions(auth, site_id, start, end)
                sessions.extend(enrich(s, site_id) for s in raw)
            except HapanaError as exc:
                rlog("[%s] could not load timetable for site %s: %s", name, site_id, exc)
                miss("error", f"Couldn't load the timetable: {exc}")
                return [Outcome(m["id"], name, "error", f"Couldn't load the timetable: {exc}")]
        rlog("[%s] %d classes in timetable", name, len(sessions))

        sites = self.db.site_names()
        outcomes: list[Outcome] = []
        wanted = set(dates)
        for rule in rules:
            found = False
            for s in sessions:
                if s["_date"] not in wanted or not matches(rule, s):
                    continue
                found = True
                self.db.backfill_rule(rule["id"], s.get("sessionName", ""), s["_start"], s.get("sessionID", ""))
                o = self._handle(m, rule, s, client, auth, rlog)
                if o:
                    o.site_name = sites.get(s["_site_id"], s["_site_id"])
                    outcomes.append(o)
            if not found:
                for d in rule_dates(rule, dates):
                    when = ampm(rule["start_time"])
                    msg = (f"No {rule['session_name'] or 'matching class'}{' at ' + when if when else ''} on the "
                           f"studio's timetable that day. The studio may have changed the time, or it's a holiday.")
                    rlog("[%s] no class matched rule '%s' on %s", name, rule["label"], d)
                    self.db.save_miss(m["id"], rule["id"], d.isoformat(), "not_found", msg)
                    outcomes.append(Outcome(m["id"], name, "not_found", msg,
                                            session_name=rule["session_name"] or rule["label"],
                                            session_date=d.isoformat(), start_time=rule["start_time"],
                                            site_name=sites.get(rule["site_id"], "")))
        return outcomes

    def _pick_pack(self, m, s: dict, client: HapanaClient, auth: Auth, rlog: RunLog) -> tuple[str, str]:
        """Choose which pack pays for this class. Returns (packageSubscriptionID, description).

        Uses the saved ID while it's still valid, otherwise the pack the website would pick,
        and remembers it (so a renewed pack just keeps working). Falls back to the saved ID
        if the site won't say which packs are valid.
        """
        name, saved = m["name"], (m["package_subscription_id"] or "").strip()
        credits = s.get("validCredits") if isinstance(s.get("validCredits"), list) else None
        if credits is None:
            try:
                credits = client.valid_credits(auth, s["_site_id"], s)
            except HapanaError as exc:
                rlog("[%s] couldn't check class packs (%s)%s", name, exc, " - using saved pack" if saved else "")
                return saved, ("saved pack" if saved else f"Couldn't find a class pack to pay with: {exc}")

        usable = usable_packs(credits, s.get("creditsRequired"))
        if not usable:
            if saved:
                rlog("[%s] site listed no usable packs - trying saved pack anyway", name)
                return saved, "saved pack"
            return "", "No class pack or membership with credits left for this class"

        chosen = next((p for p in usable if p["packageSubscriptionID"] == saved), usable[0])
        pid = str(chosen["packageSubscriptionID"])
        if pid != saved:
            rlog("[%s] using %s%s", name, describe_pack(chosen),
                 " (saved pack is no longer valid)" if saved else "")
            self.db.set_member_package(m["id"], pid)
        return pid, describe_pack(chosen)

    def _handle(self, m, rule, s: dict, client: HapanaClient, auth: Auth, rlog: RunLog) -> Outcome | None:
        name = m["name"]
        ds = s["_date"].isoformat()
        label = f"{s.get('sessionName', '?')} {ds} {s['_start']}"
        base = dict(member_id=m["id"], member_name=name, session_name=s.get("sessionName", ""), session_date=ds,
                    start_time=s["_start"], instructor=s["_instructor"])

        existing = self.db.get_attempt(m["id"], s["sessionID"], ds)
        if existing and existing["status"] in TERMINAL:
            rlog("[%s] %s already handled (%s) - leaving it alone", name, label, existing["status"])
            return None
        tries = existing["tries"] if existing else 0
        # Before the booking window opens a failure says nothing about the class, so it mustn't use
        # up tries (otherwise a few early "Book now" clicks could make the bot give up for good).
        early = s["_date"] > self.opening_date()

        def give_up_or(retry_status):
            return retry_status if early or tries + 1 < self.settings.max_tries else "gave_up"

        def save(status, message="", count_try=True):
            count_try = count_try and not early
            self.db.save_attempt(member_id=m["id"], rule_id=rule["id"], session=s, session_date=ds,
                                 status=status, message=message, count_try=count_try)
            rlog("[%s] %s -> %s %s", name, label, status, message)
            return Outcome(status=status, message=message, **base)

        if self.db.is_skipped(m["id"], rule["id"], ds):
            return save("skipped", "Skipped in the app", count_try=False)

        state = booking_state(s)
        if state == "booked":
            return save("already_booked", f"Booking status on the site: {s.get('bookingStatus')}", count_try=False)
        if state == "waitlisted":
            return save("waitlisted", "On the studio's waitlist for this class", count_try=False)
        if state == "cancelled":
            # They (or the studio) cancelled it on the studio's site: never book it back.
            return save("skipped", "Cancelled on the studio's site, so it's left alone", count_try=False)
        if state == "ineligible":
            return save("failed" if early else "gave_up", INELIGIBLE_MSG)
        if state == "unknown":
            rlog("[%s] %s has booking status '%s' - trying anyway", name, label, s.get("bookingStatus"))

        reason = closed_reason(s)
        if reason:
            return save(give_up_or("not_open"), reason)

        pack_id, pack_note = self._pick_pack(m, s, client, auth, rlog)
        if not pack_id:
            return save(give_up_or("failed"), pack_note)

        try:
            try:
                result = client.checkout(auth, s, s["_site_id"], pack_id)
            except HapanaError as exc:
                if not exc.is_auth:
                    raise
                rlog("[%s] login expired at checkout, logging in again", name)
                client, auth = self._login(m, fresh=True)
                result = client.checkout(auth, s, s["_site_id"], pack_id)
        except HapanaError as exc:
            # An expired token is worth retrying (next run logs in fresh); other hard errors aren't.
            if not exc.retryable and not exc.is_auth and not early:
                return save("gave_up", str(exc))
            return save(give_up_or("failed"), str(exc))

        if result.success:
            return save("booked", f"{result.message} - paid with {pack_note}" if pack_note else result.message)
        if "already" in result.message.lower() and "book" in result.message.lower():
            return save("already_booked", result.message)
        return save(give_up_or("failed"), result.message)
