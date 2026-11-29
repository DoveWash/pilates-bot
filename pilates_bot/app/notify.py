"""Notifications to Discord (webhook) and/or Home Assistant notify services."""
from __future__ import annotations

import html
import logging
import os
import threading

import requests

from .config import Settings
from .db import DB
from .timefmt import ampm, nice_date

log = logging.getLogger(__name__)

STYLE = {
    # status: (emoji, discord colour, short text)
    "booked": ("✅", 5763719, "Booked"),
    "already_booked": ("📌", 3447003, "Already booked"),
    "waitlisted": ("🕒", 3447003, "On the waitlist"),
    "skipped": ("⏭️", 9807270, "Skipped"),
    "not_open": ("⏳", 15105570, "Not open yet - will retry"),
    "failed": ("⚠️", 15105570, "Failed - will retry"),
    "gave_up": ("❌", 15158332, "Couldn't book"),
    "login_failed": ("🔑", 15158332, "Login failed"),
    "not_found": ("❓", 9807270, "Class not found"),
    "error": ("🛑", 15158332, "Error"),
}

# Retry runs stay quiet unless something final happens.
RETRY_REPORTABLE = {"booked", "gave_up", "login_failed", "error"}
ALWAYS_QUIET = {"skipped"}
# Friends only hear the final word: "not open yet / failed - will retry" at midnight is followed a minute
# later by "booked" (or, after the last retry, "couldn't book"), so they'd just be noise.
FRIEND_INTERIM = {"not_open", "failed"}
OVERNIGHT = {"scheduled", "retry", "catchup"}
FRIEND_HINTS = {
    "login_failed": "The studio didn't accept your saved password. If you changed it, tap ⚙️ Settings → "
                    "Change my studio password.",
    "gave_up": "I've stopped trying for this one. Book it in the studio's app if a spot opens up.",
}


class Notifier:
    def __init__(self, settings: Settings, db: DB):
        self.settings = settings
        self.db = db
        if os.environ.get("SUPERVISOR_TOKEN"):
            self.ha_url = "http://supervisor/core/api"
            self.ha_token = os.environ["SUPERVISOR_TOKEN"]
        else:
            self.ha_url = os.environ.get("HA_URL", "").rstrip("/") + "/api" if os.environ.get("HA_URL") else ""
            self.ha_token = os.environ.get("HA_TOKEN", "")
        # Problems already reported tonight, so retries don't repeat "login failed" 5 more times.
        self._reported: set[tuple] = set()
        self._lock = threading.Lock()
        self.telegram = None  # set by main when the Telegram bot is on

    # -- public -----------------------------------------------------------
    def run_report(self, outcomes, kind: str):
        with self._lock:
            if kind in ("scheduled", "catchup"):
                self._reported.clear()
            if kind == "retry":
                outcomes = [o for o in outcomes if o.status in RETRY_REPORTABLE
                            and (o.member_id, o.status, o.session_date) not in self._reported]
            else:
                outcomes = [o for o in outcomes if o.status not in ALWAYS_QUIET]
            self._reported.update((o.member_id, o.status, o.session_date) for o in outcomes
                                  if o.status in ("login_failed", "error"))
        if not outcomes:
            if kind == "scheduled" and self.settings.notify_when_nothing_to_book:
                self.alert("Pilates Bot", "Nothing to book tonight.")
            return
        self._discord_report(outcomes)
        self._ha_report(outcomes)
        self._ntfy_report(outcomes)
        self._telegram_report(outcomes, kind)

    def to_member(self, member, title: str, message: str) -> list[str]:
        """Send one message straight to a person (their own channels only). Returns what was used."""
        sent = []
        if self.telegram and _get(member, "telegram_chat_id"):
            ok = self.telegram.notify(member["telegram_chat_id"],
                                      f"<b>{html.escape(title, quote=False)}</b>\n{html.escape(message, quote=False)}")
            sent.append("Telegram" if ok else "Telegram (FAILED)")
        if member["ntfy_topic"]:
            sent.append("ntfy" if self._ntfy(member["ntfy_topic"], title, message) else "ntfy (FAILED)")
        if member["ha_notify_service"]:
            ok = self._ha(member["ha_notify_service"], title, message)
            sent.append("Home Assistant" if ok else "Home Assistant (FAILED)")
        if member["discord_user_id"] and self.settings.discord_webhook_url:
            uid = discord_id(member["discord_user_id"])
            ok = self._discord({"content": f"{'<@' + uid + '> ' if uid else ''}**{title}**\n{message}",
                                "allowed_mentions": {"users": [uid] if uid else []}})
            sent.append("Discord" if ok else "Discord (FAILED)")
        return sent

    def alert(self, title: str, message: str):
        self._discord({"content": f"**{title}**\n{message}"})
        if self.settings.ha_notify_service:
            self._ha(self.settings.ha_notify_service, title, message)

    def test(self) -> list[str]:
        sent = []
        if self.settings.discord_webhook_url:
            sent.append("Discord" if self._discord({"content": "🤖 Pilates Bot test message"}) else "Discord (FAILED)")
        if self.settings.ha_notify_service:
            ok = self._ha(self.settings.ha_notify_service, "Pilates Bot", "Test message")
            sent.append("Home Assistant" if ok else "Home Assistant (FAILED)")
        return sent

    # -- formatting -------------------------------------------------------
    @staticmethod
    def _line(o) -> str:
        emoji, _, text = STYLE.get(o.status, ("•", 0, o.status))
        when = " ".join(p for p in (nice_date(o.session_date) if o.session_date else "", ampm(o.start_time)) if p)
        where = f" @ {o.site_name}" if o.site_name else ""
        detail = f" - {o.message}" if o.status not in ("booked",) and o.message else ""
        if not o.session_name:  # e.g. a login failure, which isn't about one class
            return f"{emoji} {text}{detail}"
        return f"{emoji} {o.session_name} {when}{where}: {text}{detail}"

    def _members(self) -> dict:
        return {m["id"]: m for m in self.db.members()}

    def _discord_report(self, outcomes):
        if not self.settings.discord_webhook_url:
            return
        members = self._members()
        mentions = []
        for o in outcomes:
            m = members.get(o.member_id)
            uid = discord_id(m["discord_user_id"]) if m else ""
            if uid and f"<@{uid}>" not in mentions:
                mentions.append(f"<@{uid}>")
        embeds = []
        for o in outcomes:
            emoji, colour, text = STYLE.get(o.status, ("•", 0, o.status))
            fields = [{"name": "👤 Who", "value": o.member_name, "inline": True}]
            if o.session_date:
                fields.append({"name": "📅 Date", "value": o.session_date, "inline": True})
            if o.start_time:
                fields.append({"name": "🕒 Time", "value": ampm(o.start_time), "inline": True})
            if o.instructor:
                fields.append({"name": "👩 Instructor", "value": o.instructor, "inline": True})
            if o.site_name:
                fields.append({"name": "📍 Site", "value": o.site_name, "inline": True})
            if o.message and o.status != "booked":
                fields.append({"name": "📄 Detail", "value": o.message[:1024], "inline": False})
            embeds.append({"title": f"{emoji} {text} — {o.session_name or 'Pilates Bot'}"[:256],
                           "color": colour, "fields": fields})
        for i in range(0, len(embeds), 10):  # Discord allows 10 embeds per message
            payload = {"embeds": embeds[i:i + 10],
                       "allowed_mentions": {"users": [m[2:-1] for m in mentions]}}
            if i == 0:
                payload["content"] = ("🤖 Pilates Bot " + " ".join(mentions)).strip()
            self._discord(payload)

    def _ha_report(self, outcomes):
        if not (self.ha_url and self.ha_token):
            return
        members = self._members()
        if self.settings.ha_notify_service:
            booked = sum(o.status == "booked" for o in outcomes)
            title = f"Pilates Bot: {booked} booked" if booked else "Pilates Bot"
            body = "\n".join(f"{o.member_name}: {self._line(o)}" for o in outcomes)
            self._ha(self.settings.ha_notify_service, title, body)
        by_member: dict[int, list] = {}
        for o in outcomes:
            by_member.setdefault(o.member_id, []).append(o)
        for mid, items in by_member.items():
            svc = members[mid]["ha_notify_service"] if mid in members else ""
            if svc and svc != self.settings.ha_notify_service:
                self._ha(svc, "Pilates Bot", "\n".join(self._line(o) for o in items))

    def _ntfy_report(self, outcomes):
        members = self._members()
        by_member: dict[int, list] = {}
        for o in outcomes:
            by_member.setdefault(o.member_id, []).append(o)
        for mid, items in by_member.items():
            topic = members[mid]["ntfy_topic"] if mid in members else ""
            if topic:
                booked = sum(o.status == "booked" for o in items)
                title = f"Pilates Bot: {booked} booked" if booked else "Pilates Bot"
                self._ntfy(topic, title, "\n".join(self._line(o) for o in items))

    def _telegram_report(self, outcomes, kind: str = "scheduled"):
        if not self.telegram:
            return
        members = self._members()
        by_member: dict[int, list] = {}
        for o in outcomes:
            if kind in ("scheduled", "catchup") and o.status in FRIEND_INTERIM:
                continue
            by_member.setdefault(o.member_id, []).append(o)
        for mid, items in by_member.items():
            chat = _get(members.get(mid), "telegram_chat_id")
            if chat:
                lines = [html.escape(self._line(o), quote=False) for o in items]
                hints = []
                for o in items:
                    hint = FRIEND_HINTS.get(o.status)
                    if hint and hint not in hints:
                        hints.append(hint)
                body = "\n".join(lines + ([""] + [html.escape(h, quote=False) for h in hints] if hints else []))
                # Overnight runs (midnight, its retries, catch-up after a restart) arrive silently, so
                # nobody's phone buzzes at midnight; the message is waiting in the morning.
                self.telegram.notify(chat, body, silent=kind in OVERNIGHT)

    # -- transports -------------------------------------------------------
    def _ntfy(self, topic: str, title: str, message: str) -> bool:
        server = (self.settings.ntfy_server or "https://ntfy.sh").rstrip("/")
        try:
            # JSON publishing keeps emoji/UTF-8 titles intact (HTTP headers can't carry them).
            r = requests.post(server + "/", json={"topic": topic, "title": title, "message": message,
                                                  "tags": ["robot"]}, timeout=10)
            if r.status_code >= 300:
                log.error("ntfy HTTP %s: %s", r.status_code, r.text[:200])
                return False
            return True
        except requests.RequestException as exc:
            log.error("ntfy failed: %s", exc)
            return False

    def _discord(self, payload: dict) -> bool:
        url = self.settings.discord_webhook_url
        if not url:
            return False
        try:
            r = requests.post(url, json=payload, timeout=10)
            if r.status_code >= 300:
                log.error("Discord webhook HTTP %s: %s", r.status_code, r.text[:200])
                return False
            return True
        except requests.RequestException as exc:
            log.error("Discord webhook failed: %s", exc)
            return False

    def _ha(self, service: str, title: str, message: str) -> bool:
        if not (self.ha_url and self.ha_token):
            log.warning("HA notify '%s' configured but no HA API access", service)
            return False
        service = service.removeprefix("notify.")
        try:
            r = requests.post(
                f"{self.ha_url}/services/notify/{service}",
                headers={"Authorization": f"Bearer {self.ha_token}"},
                json={"title": title, "message": message},
                timeout=10,
            )
            if r.status_code >= 300:
                log.error("HA notify %s HTTP %s: %s", service, r.status_code, r.text[:200])
                return False
            return True
        except requests.RequestException as exc:
            log.error("HA notify %s failed: %s", service, exc)
            return False


def discord_id(value) -> str:
    """A Discord user ID for an @mention: the long number (e.g. '123456789012345678'), also accepted as '<@123…>'.
    Usernames can't be mentioned by a webhook, and one in the list makes Discord reject the whole message
    (HTTP 400 allowed_mentions), so anything else gives ''."""
    v = str(value or "").strip().removeprefix("<@").removeprefix("!").removesuffix(">")
    return v if v.isdigit() and 15 <= len(v) <= 21 else ""


def _get(row, key: str):
    """Column value from a sqlite Row (or dict), '' if the row or column is missing."""
    if row is None:
        return ""
    try:
        return row[key] or ""
    except (KeyError, IndexError):
        return ""
