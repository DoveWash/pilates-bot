"""The Telegram bot: friends book classes by tapping buttons in a Telegram chat.

Why Telegram: the bot *fetches* messages from Telegram (long polling), so nothing on your home
network is opened to the internet, and no domain or tunnel is needed.

Security model
* Only private (one-to-one) chats are answered. If someone adds the bot to a group it leaves.
* A chat only does anything once it is connected to a person, and the only way to connect is a
  one-time invite link the admin makes (t.me/<bot>?start=<token>). Unknown chats get a short
  "this is a private bot" reply and nothing else.
* Each chat only ever sees and changes its own person's bookings.
* The studio password a friend sends is deleted from the chat straight away, checked with the
  studio, and stored encrypted (same Vault as everywhere else).
* Callback buttons carry short ids; anything that refers to a class is looked up in this chat's
  own server-side state, so a tampered button can't reach someone else's data.
"""
from __future__ import annotations

import html
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import requests

from .booking import WEEKDAYS, book_class, booking_run_passed, upcoming_rows
from .engine import INELIGIBLE_MSG, booking_state, closed_reason, describe_pack, matches
from .hapana import HapanaError
from .notify import STYLE
from .timefmt import ampm

log = logging.getLogger(__name__)

# Reply-keyboard buttons (always on screen, at the bottom of the chat).
BTN_BOOK = "➕ Add a class"
BTN_UPCOMING = "🗓 My schedule"
BTN_MINE = "🔁 Weekly bookings"
BTN_SETTINGS = "⚙️ Settings"
# Labels from before v2.5.3: chats keep their old keyboard until the bot next sends one, so still accept them.
OLD_BOOK, OLD_UPCOMING, OLD_MINE = "📅 Book a class", "🗓 Coming up", "⭐ My classes"
ADD_INTRO = ("<b>Add a class</b>\nPick a class, then choose <i>Just this once</i> or "
             "<i>Every week</i>.\n\n")
MENU_BUTTONS = (BTN_BOOK, BTN_UPCOMING, BTN_MINE, BTN_SETTINGS, OLD_BOOK, OLD_UPCOMING, OLD_MINE)
MENU = {"keyboard": [[{"text": BTN_BOOK}, {"text": BTN_UPCOMING}], [{"text": BTN_MINE}, {"text": BTN_SETTINGS}]],
        "resize_keyboard": True, "is_persistent": True}
NO_MENU = {"remove_keyboard": True}

STEP_TTL = 15 * 60       # a half-finished "type your email/password" step expires after 15 minutes
DAYS_PER_PAGE = 7
MAX_CLASS_BUTTONS = 30
MAX_TEXT = 4000          # Telegram's limit is 4096


def esc(text) -> str:
    return html.escape(str(text or ""), quote=False)


def fit(text: str) -> str:
    """Keep a message under Telegram's limit, cutting at a line break so no HTML tag is cut in half."""
    if len(text) <= MAX_TEXT:
        return text
    cut = text.rfind("\n", 0, MAX_TEXT - 40)
    return text[:cut if cut > 0 else MAX_TEXT - 40] + "\n…(more not shown)"


def plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def status_text(status: str) -> str:
    emoji, _, text = STYLE.get(status, ("•", 0, status))
    return f"{emoji} {text}"


class TelegramAPI:
    """The few Bot API calls we use. Raises TelegramError on failure."""

    def __init__(self, token: str, timeout: int = 60):
        self.base = f"https://api.telegram.org/bot{token}/"
        self.timeout = timeout
        self.http = requests.Session()

    def call(self, method: str, **params):
        try:
            r = self.http.post(self.base + method, json={k: v for k, v in params.items() if v is not None},
                               timeout=self.timeout)
            data = r.json()
        except (requests.RequestException, ValueError) as exc:
            # Never log the URL: it contains the bot token.
            raise TelegramError(f"{method}: {type(exc).__name__}") from None
        if not isinstance(data, dict):
            raise TelegramError(f"{method}: unexpected reply")
        if not data.get("ok"):
            raise TelegramError(f"{method}: {data.get('description', 'failed')}", data.get("error_code"))
        return data.get("result")


class TelegramError(Exception):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


class TelegramBot:
    def __init__(self, db, vault, settings, engine, notifier, api=None):
        self.db = db
        self.vault = vault
        self.settings = settings
        self.engine = engine
        self.notifier = notifier
        self.api = api or TelegramAPI(settings.telegram_bot_token)
        self.username = ""
        self._state: dict[int, dict] = {}      # chat_id -> conversation state
        self._chat_locks: dict[int, threading.Lock] = {}
        self._locks_lock = threading.Lock()
        self._stop = threading.Event()
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="telegram")
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------ running
    def start(self):
        self._thread = threading.Thread(target=self._poll_forever, name="telegram-poll", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def connect(self) -> str:
        """Check the token and learn the bot's @username (needed for invite links)."""
        me = self.api.call("getMe")
        self.username = me.get("username", "")
        # Long polling doesn't work while a webhook is set.
        self.api.call("deleteWebhook", drop_pending_updates=False)
        return self.username

    def _poll_forever(self):
        offset = None
        delay = 5
        while not self._stop.is_set():
            try:
                if not self.username:
                    self.connect()
                    log.info("Telegram bot @%s is running", self.username)
                updates = self.api.call("getUpdates", offset=offset, timeout=50,
                                        allowed_updates=["message", "callback_query", "my_chat_member"])
                delay = 5
                for u in updates or []:
                    offset = u["update_id"] + 1
                    self._pool.submit(self._safe_handle, u)
            except TelegramError as exc:
                if exc.code == 401:
                    log.error("Telegram bot token was rejected - check telegram_bot_token. Stopping the bot.")
                    return
                log.warning("Telegram: %s (retrying in %ss)", exc, delay)
                self._stop.wait(delay)
                delay = min(delay * 2, 300)
            except Exception:  # noqa: BLE001 - never let the polling thread die
                log.exception("Telegram polling error (retrying in %ss)", delay)
                self._stop.wait(delay)
                delay = min(delay * 2, 300)

    def invite_link(self, token: str) -> str:
        return f"https://t.me/{self.username}?start={token}" if self.username else ""

    # ----------------------------------------------------------------- sending
    def send(self, chat_id, text: str, markup=None, **kw):
        text = fit(text)
        try:
            return self.api.call("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                                 reply_markup=markup, disable_web_page_preview=True, **kw)
        except TelegramError as exc:
            if "parse" in str(exc).lower():   # broken HTML: still deliver it, as plain text
                try:
                    return self.api.call("sendMessage", chat_id=chat_id, text=plain(text), reply_markup=markup,
                                         disable_web_page_preview=True, **kw)
                except TelegramError as exc2:
                    exc = exc2
            log.warning("Telegram send to %s failed: %s", chat_id, exc)
            return None

    def edit(self, chat_id, message_id, text: str, markup=None):
        """Replace a menu message in place, so tapping through menus doesn't clutter the chat."""
        try:
            return self.api.call("editMessageText", chat_id=chat_id, message_id=message_id, text=fit(text),
                                 parse_mode="HTML", reply_markup=markup or {"inline_keyboard": []},
                                 disable_web_page_preview=True)
        except TelegramError as exc:
            if "not modified" in str(exc):
                return None
            return self.send(chat_id, text, markup)

    def notify(self, chat_id, text: str, silent: bool = False) -> bool:
        """Used by the Notifier for booking results. silent=True: arrives without a sound or buzz."""
        kw = {"disable_notification": True} if silent else {}
        return self.send(chat_id, text, **kw) is not None

    def _delete(self, chat_id, message_id):
        try:
            self.api.call("deleteMessage", chat_id=chat_id, message_id=message_id)
            return True
        except TelegramError as exc:
            log.warning("Couldn't delete a password message: %s", exc)
            return False

    def _admin_alert(self, text: str):
        try:
            self.notifier.alert("Pilates Bot", text)
        except Exception:  # noqa: BLE001
            log.exception("Telegram admin alert failed")

    # ---------------------------------------------------------------- dispatch
    def _lock_for(self, chat_id) -> threading.Lock:
        with self._locks_lock:
            return self._chat_locks.setdefault(chat_id, threading.Lock())

    def _safe_handle(self, update: dict):
        try:
            self.handle(update)
        except Exception:  # noqa: BLE001 - one bad update must never stop the bot
            log.exception("Telegram update failed")
            chat = ((update.get("message") or {}).get("chat")
                    or ((update.get("callback_query") or {}).get("message") or {}).get("chat") or {})
            if chat.get("type") == "private":
                self.send(chat["id"], "Sorry, something went wrong. Please try again.")

    def handle(self, update: dict):
        if "my_chat_member" in update:
            chat = update["my_chat_member"].get("chat", {})
            if chat.get("type") != "private":
                self._leave(chat.get("id"))
            return
        if "callback_query" in update:
            cq = update["callback_query"]
            msg = cq.get("message") or {}
            chat = msg.get("chat") or {}
            if chat.get("type") != "private":
                return
            with self._lock_for(chat["id"]):
                self._on_button(chat["id"], msg.get("message_id"), cq)
            return
        msg = update.get("message")
        if not msg:
            return
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            self._leave(chat.get("id"))
            return
        with self._lock_for(chat["id"]):
            self._on_message(chat["id"], msg)

    def _leave(self, chat_id):
        if chat_id is None:
            return
        try:
            self.api.call("leaveChat", chat_id=chat_id)
        except TelegramError:
            pass

    # ------------------------------------------------------------ text messages
    def _on_message(self, chat_id: int, msg: dict):
        text = (msg.get("text") or "").strip()
        st = self._state.get(chat_id)
        if st and st.get("step") and time.monotonic() - st.get("at", 0) > STEP_TTL:
            st.pop("step", None)
            st.pop("invite_id", None)

        if text.startswith("/start"):
            arg = text[len("/start"):].strip()
            return self._start(chat_id, arg, msg)

        member = self.db.member_by_telegram(chat_id)
        step = (st or {}).get("step")
        if step and text in MENU_BUTTONS:
            st.pop("step", None)  # tapped a menu button instead of answering: never treat it as a password
            step = None
        if step:
            return self._on_step(chat_id, member, step, text, msg)
        if not member:
            return self.send(chat_id, "Hi! This is a private booking bot. To use it you need an invite link "
                                      "from the person who set it up.", NO_MENU)
        if text in (OLD_BOOK, OLD_UPCOMING, OLD_MINE):
            self.send(chat_id, "I've renamed the buttons at the bottom to make them clearer 👇", MENU)
        if text in (BTN_BOOK, OLD_BOOK, "/book"):
            return self._book_start(chat_id, None)
        if text in (BTN_UPCOMING, OLD_UPCOMING, "/upcoming", "/schedule"):
            return self._upcoming(chat_id, None)
        if text in (BTN_MINE, OLD_MINE, "/classes", "/weekly"):
            return self._mine(chat_id, None)
        if text in (BTN_SETTINGS, "/settings"):
            return self._settings(chat_id, None)
        if text in ("/help", "/menu"):
            return self._help(chat_id, member)
        return self.send(chat_id, "Use the buttons at the bottom of the chat 👇", MENU)

    def _start(self, chat_id: int, token: str, msg: dict):
        member = self.db.member_by_telegram(chat_id)
        if not token:
            if member:
                return self._help(chat_id, member)
            return self.send(chat_id, "Hi! This is a private booking bot. To use it you need an invite link "
                                      "from the person who set it up.", NO_MENU)
        inv = self.db.invite(token)
        if not inv:
            if member:
                return self._help(chat_id, member)
            return self.send(chat_id, "That invite link has expired or was already used. Ask whoever sent it "
                                      "for a new one.", NO_MENU)

        if inv["link_member_id"]:
            target = self.db.member(inv["link_member_id"])
            if not target:
                return self.send(chat_id, "That invite is for someone who has since been removed.", NO_MENU)
            self.db.set_member_telegram(target["id"], chat_id)
            self.db.use_invite(inv["id"], target["id"])
            log.info("Telegram: chat connected to %s via invite %s", target["name"], inv["id"])
            self._admin_alert(f"📱 Telegram connected to {target['name']}.")
            self.send(chat_id, f"✅ Connected. This chat now manages <b>{esc(target['name'])}</b>'s classes.", MENU)
            return self._help(chat_id, target, intro=False)

        if member:
            return self.send(chat_id, f"This chat is already set up for {esc(member['name'])}.", MENU)
        first = ((msg.get("from") or {}).get("first_name") or "").strip()
        self._state[chat_id] = {"step": "email", "invite_id": inv["id"], "token": token,
                                "name": (inv["note"] or first or "Friend")[:60], "at": time.monotonic()}
        self.send(chat_id,
                  "👋 Hi! You've been invited to <b>Pilates Bot</b>. It books your classes the moment they open, "
                  "so you never miss a spot.\n\n"
                  "First, connect your studio account. <b>What email do you use to log in to the studio's app "
                  "or website?</b>", NO_MENU)

    def _on_step(self, chat_id: int, member, step: str, text: str, msg: dict):
        st = self._state[chat_id]
        st["at"] = time.monotonic()
        if text in ("/cancel", "cancel", "Cancel"):
            self._state.pop(chat_id, None)
            return self.send(chat_id, "Cancelled.", MENU if member else NO_MENU)

        if step == "email":
            if "@" not in text or " " in text or len(text) > 200:
                return self.send(chat_id, "That doesn't look like an email address. Please type the email you "
                                          "use for the studio's app.")
            if self.db.member_by_email(text):
                self._state.pop(chat_id, None)
                return self.send(chat_id, "That email is already set up. Ask whoever invited you to connect "
                                          "Telegram to your existing account.", NO_MENU)
            st.update(step="password", email=text)
            return self.send(chat_id, "Thanks. Now type your <b>studio password</b>.\n\n"
                                      "🔒 I'll delete your message straight away, check it with the studio, and "
                                      "store it encrypted. It's only ever used to book classes for you. "
                                      "(Type /cancel to stop.)")

        if step in ("password", "newpw"):
            deleted = self._delete(chat_id, msg.get("message_id"))
            if not text:
                return self.send(chat_id, "Please type your password as a message.")
            if step == "newpw":
                return self._finish_new_password(chat_id, member, text, deleted)
            return self._finish_join(chat_id, st, text, deleted)

    def _finish_join(self, chat_id: int, st: dict, password: str, deleted: bool):
        inv = self.db.invite(st.get("token", ""))
        if not inv or inv["id"] != st.get("invite_id"):
            self._state.pop(chat_id, None)
            return self.send(chat_id, "That invite has expired. Ask whoever sent it for a new one.", NO_MENU)
        self.send(chat_id, "Checking with the studio…")
        try:
            self.engine.check_credentials(st["email"], password)
        except HapanaError as exc:
            if exc.retryable:
                return self.send(chat_id, "I couldn't reach the studio's booking site just now. Please send your "
                                          "password again in a minute.")
            self.db.invite_failed(inv["id"])
            if not self.db.invite(st["token"]):
                self._state.pop(chat_id, None)
                return self.send(chat_id, "That didn't work too many times, so this invite has been locked. Ask "
                                          "whoever invited you for a new link.", NO_MENU)
            st["step"] = "email"
            return self.send(chat_id, "The studio didn't accept that email and password. Let's try again: what "
                                      "email do you use for the studio's app?")
        if self.db.member_by_email(st["email"]):
            self._state.pop(chat_id, None)
            return self.send(chat_id, "That email is already set up.", NO_MENU)
        member_id = self.db.save_member(None, name=st["name"], email=st["email"],
                                        password_enc=self.vault.encrypt(password), package_subscription_id="",
                                        discord_user_id="", ha_notify_service="", ntfy_topic="", enabled=1)
        self.db.set_member_telegram(member_id, chat_id)
        self.db.use_invite(inv["id"], member_id)
        self._state.pop(chat_id, None)
        log.info("Telegram: %s joined via invite %s", st["name"], inv["id"])
        self._admin_alert(f"👋 {st['name']} joined via Telegram ({st['email']}).")
        note = "" if deleted else ("\n\n⚠️ I couldn't delete your password message. Please delete it yourself "
                                   "(press and hold it → Delete).")
        self.send(chat_id, f"🎉 You're all set, <b>{esc(st['name'])}</b>! Your studio login works.{note}", MENU)
        return self._help(chat_id, self.db.member(member_id), intro=False)

    def _finish_new_password(self, chat_id: int, member, password: str, deleted: bool):
        if not member:
            self._state.pop(chat_id, None)
            return
        try:
            self.engine.check_credentials(member["email"], password)
        except HapanaError as exc:
            if exc.retryable:
                return self.send(chat_id, "I couldn't reach the studio just now. Send it again in a minute.")
            return self.send(chat_id, "The studio didn't accept that password. Type it again, or /cancel.")
        self.db.set_member_password(member["id"], self.vault.encrypt(password))
        self.engine.forget_login(member["id"])
        self.engine.clear_timetable_cache()
        self._state.pop(chat_id, None)
        note = "" if deleted else " Please delete your password message (press and hold it → Delete)."
        return self.send(chat_id, f"✅ Password updated and checked with the studio.{note}", MENU)

    def _help(self, chat_id: int, member, intro: bool = True):
        lines = []
        if intro:
            lines.append(f"Hi {esc(member['name'])} 👋")
        lines += [
            "Here's how it works:",
            f"• <b>{BTN_BOOK}</b>: pick a class, then <i>just this once</i> or <i>every week</i>. "
            f"I book it at {ampm(self.settings.run_at)}, {self.settings.days_ahead} days before, the moment it opens.",
            f"• <b>{BTN_UPCOMING}</b>: your next 2 weeks, date by date, and whether each one is booked. "
            f"Tap <i>Skip</i> for a week you can't make.",
            f"• <b>{BTN_MINE}</b>: the classes I book for you every week. Stop one for good here.",
            f"• <b>{BTN_SETTINGS}</b>: pause everything, change your password, or leave.",
            "",
            "I'll message you here when a class is booked, or if something goes wrong.",
            "",
            "🔒 Privacy tip: in Telegram go to Settings → Privacy and Security → Phone Number and set both "
            "options to <i>My Contacts</i>.",
        ]
        if not member["enabled"]:
            lines.insert(0, "⏸ Your bookings are paused. Turn them back on in ⚙️ Settings.\n")
        return self.send(chat_id, "\n".join(lines), MENU)

    # ----------------------------------------------------------------- buttons
    def _on_button(self, chat_id: int, message_id, cq: dict):
        data = cq.get("data") or ""
        try:
            self.api.call("answerCallbackQuery", callback_query_id=cq.get("id"))
        except TelegramError:
            pass
        member = self.db.member_by_telegram(chat_id)
        if not member:
            return self.edit(chat_id, message_id, "This chat isn't connected any more. Ask for a new invite link.")
        kind, _, arg = data.partition(":")
        handlers = {
            "book": lambda: self._book_start(chat_id, message_id),
            "site": lambda: self._days(chat_id, message_id, arg),
            "day": lambda: self._classes(chat_id, message_id, arg),
            "cls": lambda: self._class_detail(chat_id, message_id, arg),
            "once": lambda: self._do_book(chat_id, message_id, arg, weekly=False),
            "week": lambda: self._do_book(chat_id, message_id, arg, weekly=True),
            "up": lambda: self._upcoming(chat_id, message_id),
            "skip": lambda: self._toggle_skip(chat_id, message_id, arg),
            "mine": lambda: self._mine(chat_id, message_id),
            "stop": lambda: self._confirm_stop(chat_id, message_id, arg),
            "stop!": lambda: self._do_stop(chat_id, message_id, arg),
            "set": lambda: self._settings(chat_id, message_id),
            "pause": lambda: self._toggle_pause(chat_id, message_id),
            "pw": lambda: self._ask_new_password(chat_id, message_id),
            "packs": lambda: self._packs(chat_id, message_id),
            "del": lambda: self._confirm_delete(chat_id, message_id),
            "del!": lambda: self._do_delete(chat_id, message_id),
            "noop": lambda: None,
        }
        handler = handlers.get(kind)
        if handler:
            return handler()

    def _me(self, chat_id: int):
        return self.db.member_by_telegram(chat_id)

    def _show(self, chat_id, message_id, text, markup=None):
        if message_id:
            return self.edit(chat_id, message_id, text, markup)
        return self.send(chat_id, text, markup)

    def _chat(self, chat_id: int) -> dict:
        return self._state.setdefault(chat_id, {})

    # -- book: site -> day -> class -> once/weekly
    def _book_start(self, chat_id: int, message_id):
        m = self._me(chat_id)
        if not m["enabled"]:
            return self._show(chat_id, message_id, "⏸ Your bookings are paused. Turn them back on first.",
                              {"inline_keyboard": [[{"text": "▶️ Resume bookings", "callback_data": "pause"}]]})
        sites = self.db.sites()
        if not sites:
            return self._show(chat_id, message_id, "No studios are set up yet.")
        if len(sites) == 1:
            return self._days(chat_id, message_id, "0")
        rows = [[{"text": f"📍 {s['name']}", "callback_data": f"site:{i}"}] for i, s in enumerate(sites)]
        return self._show(chat_id, message_id, ADD_INTRO + "Which studio?", {"inline_keyboard": rows})

    def _site(self, idx: str):
        sites = self.db.sites()
        try:
            return sites[int(idx)]
        except (ValueError, IndexError):
            return None

    def _days(self, chat_id: int, message_id, arg: str):
        site_idx, _, page = arg.partition(",")
        site = self._site(site_idx)
        if not site:
            return self._book_start(chat_id, message_id)
        page_no = max(0, min(int(page or 0) if page.isdigit() else 0, 3))
        today = self.engine.today()
        start = today + timedelta(days=page_no * DAYS_PER_PAGE)
        days = [start + timedelta(days=i) for i in range(DAYS_PER_PAGE)]
        rows, row = [], []
        for d in days:
            label = "Today" if d == today else ("Tomorrow" if d == today + timedelta(days=1)
                                                else f"{WEEKDAYS[d.weekday()]} {d.day}")
            row.append({"text": label, "callback_data": f"day:{site_idx},{d:%Y%m%d}"})
            if len(row) == 3:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        nav = []
        if page_no > 0:
            nav.append({"text": "‹ Earlier", "callback_data": f"site:{site_idx},{page_no - 1}"})
        if page_no < 3:
            nav.append({"text": "Later ›", "callback_data": f"site:{site_idx},{page_no + 1}"})
        rows.append(nav)
        if len(self.db.sites()) > 1:
            rows.append([{"text": "‹ Change studio", "callback_data": "book"}])
        intro = ADD_INTRO if len(self.db.sites()) == 1 and page_no == 0 else ""
        return self._show(chat_id, message_id, f"{intro}📍 <b>{esc(site['name'])}</b>\nWhich day?",
                          {"inline_keyboard": rows})

    def _classes(self, chat_id: int, message_id, arg: str):
        site_idx, _, ds = arg.partition(",")
        site = self._site(site_idx)
        try:
            d = datetime.strptime(ds, "%Y%m%d").date()
        except ValueError:
            d = None
        if not site or not d:
            return self._book_start(chat_id, message_id)
        m = self._me(chat_id)
        self._show(chat_id, message_id, f"Loading {d:%a %d %b}…")
        try:
            sessions = self.engine.timetable(m, site["id"], d, d)
        except (HapanaError, ValueError) as exc:
            log.warning("Telegram timetable for %s failed: %s", m["name"], exc)
            return self._show(chat_id, message_id, "I couldn't load the timetable from the studio just now. "
                                                   "Please try again in a minute.",
                              {"inline_keyboard": [[{"text": "Try again", "callback_data": f"day:{arg}"}]]})
        now = datetime.now(self.engine.tz)
        sessions = [s for s in sessions if s.get("_date") == d
                    and not (d == now.date() and s.get("_start", "") <= now.strftime("%H:%M"))]
        sessions.sort(key=lambda s: s.get("_start", ""))
        mine = self.db.rules_for_member(m["id"])
        attempts = {(a["session_id"], a["session_date"]): a for a in self.db.attempts_between(d.isoformat(), d.isoformat())
                    if a["member_id"] == m["id"]}
        picks = []
        rows = []
        # Each class list gets its own number, carried in its buttons ("cls:<list>.<n>"). The chat only
        # remembers the newest list, so a button on an older message can't pick a class from a newer one.
        chat = self._chat(chat_id)
        ver = chat["picks_v"] = chat.get("picks_v", 0) % 9999 + 1
        for s in sessions[:MAX_CLASS_BUTTONS]:
            a = attempts.get((s.get("sessionID"), d.isoformat()))
            planned = any(matches(r, s) for r in mine)
            state = booking_state(s)
            booked = (a is not None and a["status"] in ("booked", "already_booked")) or state == "booked"
            waitlisted = state == "waitlisted" or (a is not None and a["status"] == "waitlisted")
            closed = closed_reason(s)
            mark = "✅ " if booked else "🕒 " if waitlisted else "⭐ " if planned else ""
            tag = ("" if booked or waitlisted else " · not on your pack" if state == "ineligible"
                   else " · full" if closed.startswith("Class is full") else "")
            picks.append({"site_id": site["id"], "site_idx": site_idx, "session_id": s.get("sessionID", ""),
                          "name": s.get("sessionName", ""), "start": s.get("_start", ""), "date": d.isoformat(),
                          "instructor": s.get("_instructor", ""), "status": str(s.get("sessionStatus") or ""),
                          "closed": closed, "ineligible": state == "ineligible", "waitlisted": waitlisted,
                          "booked": booked, "planned": planned})
            label = f"{mark}{ampm(s.get('_start', ''))}  {s.get('sessionName', '')}"
            rows.append([{"text": (label[:60 - len(tag)] + tag) if tag else label[:60],
                          "callback_data": f"cls:{ver}.{len(picks) - 1}"}])
        chat["picks"] = picks
        rows.append([{"text": "‹ Other days", "callback_data": f"site:{site_idx}"}])
        if not sessions:
            text = f"📍 {esc(site['name'])}, <b>{d:%a %d %b}</b>\nNo classes left on this day."
        else:
            text = (f"📍 {esc(site['name'])}, <b>{d:%a %d %b}</b>\nTap a class."
                    + ("\n✅ = booked  ⭐ = I'll book it for you" if any(p["booked"] or p["planned"] for p in picks) else "")
                    + ("\n🕒 = you're on the waitlist" if any(p["waitlisted"] for p in picks) else ""))
        return self._show(chat_id, message_id, text, {"inline_keyboard": rows})

    def _pick(self, chat_id: int, arg: str):
        """The class a button refers to, or None if the button is from an older list (or the bot restarted)."""
        chat = self._chat(chat_id)
        ver, _, idx = arg.partition(".")
        try:
            if not idx or int(ver) != chat.get("picks_v"):
                return None
            return chat.get("picks", [])[int(idx)]
        except (ValueError, IndexError):
            return None

    def _stale(self, chat_id: int, message_id):
        return self._show(chat_id, message_id, "That list is out of date, so I didn't book anything. Pick the "
                                               "class again:", {"inline_keyboard": [[{"text": BTN_BOOK,
                                                                                      "callback_data": "book"}]]})

    def _class_detail(self, chat_id: int, message_id, arg: str):
        p = self._pick(chat_id, arg)
        if not p:
            return self._stale(chat_id, message_id)
        d = date.fromisoformat(p["date"])
        opening = self.engine.opening_date()
        lines = [f"<b>{esc(p['name'])}</b>", f"{d:%A %d %B}, {ampm(p['start'])}"]
        if p["instructor"]:
            lines.append(f"with {esc(p['instructor'])}")
        if p["booked"]:
            lines.append("\n✅ You're already booked into this one.")
        elif p.get("waitlisted"):
            lines.append("\n🕒 You're on the studio's waitlist for this one.")
        elif p.get("ineligible"):
            lines.append(f"\n⛔ {INELIGIBLE_MSG}. Check your packs in ⚙️ Settings.")
        elif d <= opening and p.get("closed"):
            lines.append(f"\n⛔ {p['closed']}, so I can't book it right now. <i>Every week</i> still books "
                         f"the weeks after this one.")
        elif d <= opening:
            lines.append("\nBooking is open, so I'll book it straight away.")
        else:
            opens = d - timedelta(days=self.settings.days_ahead)
            lines.append(f"\nBooking opens {opens:%a %d %b} at {ampm(self.settings.run_at)}. I'll book it then.")
        lines.append("\nBook just this once, or every week?")
        rows = [[{"text": "Just this once", "callback_data": f"once:{arg}"},
                 {"text": "🔁 Every week", "callback_data": f"week:{arg}"}],
                [{"text": "‹ Back", "callback_data": f"day:{p['site_idx']},{d:%Y%m%d}"}]]
        return self._show(chat_id, message_id, "\n".join(lines), {"inline_keyboard": rows})

    def _do_book(self, chat_id: int, message_id, arg: str, weekly: bool):
        p = self._pick(chat_id, arg)
        m = self._me(chat_id)
        if not p:
            return self._stale(chat_id, message_id)
        if not m["enabled"]:
            return self._show(chat_id, message_id, "⏸ Your bookings are paused. Turn them back on in ⚙️ Settings.")
        d = date.fromisoformat(p["date"])
        if d < self.engine.today():
            return self._show(chat_id, message_id, "That class has already happened.")
        is_open = d <= self.engine.opening_date()
        back = {"inline_keyboard": [[{"text": "‹ Back", "callback_data": f"day:{p['site_idx']},{d:%Y%m%d}"}]]}
        # A full class can still be booked every week (later weeks may have room); a class their pack
        # doesn't cover can't, so don't save a booking that would fail every week.
        if not p["booked"] and (p.get("ineligible") or (not weekly and is_open and p.get("closed"))):
            why = INELIGIBLE_MSG if p.get("ineligible") else p["closed"]
            return self._show(chat_id, message_id, f"⛔ {esc(why)}, so I can't book this one. If a spot opens up, "
                                                   f"book it in the studio's app.", back)
        self._show(chat_id, message_id, "Booking…" if is_open else "Saving…")
        # notify=False: the reply below is the result, so don't also send it as a separate message.
        reply = book_class(self.db, self.engine, self.settings, member_ids=[m["id"]], site_id=p["site_id"],
                           session_id=p["session_id"], d=d, name=p["name"], start=p["start"], weekly=weekly,
                           notify=False)
        self._admin_alert(f"{m['name']} (Telegram) {'added every week' if weekly else 'added'}: {p['name']} "
                          f"{WEEKDAYS[d.weekday()]} {d:%d %b} {ampm(p['start'])}. {reply.message}")
        icon = "✅" if reply.ok else "⚠️"
        rows = [[{"text": "➕ Add another", "callback_data": f"day:{p['site_idx']},{d:%Y%m%d}"},
                 {"text": BTN_UPCOMING, "callback_data": "up"}]]
        return self._show(chat_id, message_id, f"{icon} {esc(self._friendly(reply.message, m['name']))}",
                          {"inline_keyboard": rows})

    @staticmethod
    def _friendly(message: str, name: str) -> str:
        return message.replace(f" for {name} ", " for you ").replace(f"{name}: ", "")

    # -- coming up / skip
    def _upcoming(self, chat_id: int, message_id):
        m = self._me(chat_id)
        today = self.engine.today()
        rows_data = upcoming_rows(self.db, self.settings, today, days=14, member_ids={m["id"]})
        if not m["enabled"]:
            return self._show(chat_id, message_id, "⏸ Your bookings are paused, so nothing is coming up.",
                              {"inline_keyboard": [[{"text": "▶️ Resume bookings", "callback_data": "pause"}]]})
        if not rows_data:
            return self._show(chat_id, message_id, "<b>My schedule</b>\nNothing in the next two weeks yet.",
                              {"inline_keyboard": [[{"text": BTN_BOOK, "callback_data": "book"}]]})
        lines = ["<b>My schedule</b>: your next 2 weeks\n✅ means you're booked. Tap <i>Skip</i> for a week you "
                 "can't make; your weekly booking carries on after it."]
        buttons = []
        sites = self.db.sites()
        site_names = {s["id"]: s["name"] for s in sites}
        site_idx = {s["id"]: i for i, s in enumerate(sites)}
        for r in rows_data[:20]:
            d, rule = r["date"], r["rule"]
            when = ampm(rule["start_time"])
            a, miss = r["attempt"], r["miss"]
            if a and a["status"] in ("not_open", "failed") and booking_run_passed(self.settings, r["opens"]):
                # Not booked, and its booking night is over, so nothing will retry it.
                state = f"⚠️ <b>Not booked</b>: {esc(a['message'] or 'the studio said no')}"
            elif a:
                state = status_text(a["status"])
            elif r["skipped"]:
                state = "⏭ Skipping"
            elif miss and miss["status"] == "login_failed":
                state = "🔑 <b>Not booked</b>: the studio didn't accept your password. Update it in ⚙️ Settings"
            elif miss and miss["status"] == "not_found":
                state = (f"⚠️ <b>Not booked</b>: there was no {esc(when)} class to book. The studio may have "
                         f"changed the time")
            elif miss:
                state = "⚠️ <b>Not booked</b>: I couldn't reach the studio that night"
            elif r["late"]:
                state = "📅 Added after booking opened, so it's not booked. Tap below to book it now"
            elif r["missed"]:
                state = "⚠️ <b>Not booked</b>. Tap below to see what's on that day"
            elif r["opens"] <= today:
                state = "⏳ Booking soon"
            else:
                state = f"books {r['opens']:%a %d %b}"
            lines.append(f"\n<b>{d:%a %d %b}</b> {esc(when)}  {esc(rule['session_name'] or rule['label'])}"
                         f"\n{esc(site_names.get(rule['site_id'], ''))} · {state}")
            if (r["missed"] or r["miss"] or r["late"]) and rule["site_id"] in site_idx:
                buttons.append([{"text": f"📅 See classes on {d:%a %d %b}",
                                 "callback_data": f"day:{site_idx[rule['site_id']]},{d:%Y%m%d}"}])
            elif not r["attempt"]:
                buttons.append([{"text": f"{'↩️ Un-skip' if r['skipped'] else '⏭ Skip'} {d:%a %d} {when}"[:60],
                                 "callback_data": f"skip:{rule['id']},{d:%Y%m%d}"}])
        lines.append("\nAlready booked and can't make it? Cancel in the studio's app as usual. I won't book it again.")
        buttons.append([{"text": "↻ Refresh", "callback_data": "up"},
                        {"text": BTN_MINE, "callback_data": "mine"}])
        return self._show(chat_id, message_id, "\n".join(lines), {"inline_keyboard": buttons})

    def _own_rule(self, m, rule_id_text: str):
        try:
            rule_id = int(rule_id_text)
        except ValueError:
            return None
        r = self.db.rule(rule_id)
        return r if r and m["id"] in self.db.rule_member_ids(rule_id) else None

    def _toggle_skip(self, chat_id: int, message_id, arg: str):
        m = self._me(chat_id)
        rid, _, ds = arg.partition(",")
        r = self._own_rule(m, rid)
        try:
            d = datetime.strptime(ds, "%Y%m%d").date()
        except ValueError:
            d = None
        if r and d and not self.db.get_attempt_for_rule(m["id"], r["id"], d.isoformat()):
            self.db.toggle_skip(m["id"], r["id"], d.isoformat())
        return self._upcoming(chat_id, message_id)

    # -- my classes / stop
    def _mine(self, chat_id: int, message_id):
        m = self._me(chat_id)
        today = self.engine.today().isoformat()
        rules = [r for r in self.db.rules_for_member(m["id"]) if not r["on_date"] or r["on_date"] >= today]
        rules.sort(key=lambda r: (bool(r["on_date"]), r["on_date"] or "", r["weekday"] or 0, r["start_time"] or ""))
        if not rules:
            return self._show(chat_id, message_id,
                              "<b>Weekly bookings</b>\nYou don't have any yet. Tap ➕ Add a class, pick one and "
                              "choose <i>Every week</i>.",
                              {"inline_keyboard": [[{"text": BTN_BOOK, "callback_data": "book"}]]})
        sites = self.db.site_names()
        lines = ["<b>Weekly bookings</b>\nI book these for you automatically. <i>Stop</i> ends one for good. "
                 f"To miss just one week, use {BTN_UPCOMING} instead."]
        buttons = []
        for r in rules:
            when = f"Every {WEEKDAYS[r['weekday']]}" if not r["on_date"] else \
                date.fromisoformat(r["on_date"]).strftime("%a %d %b")
            what = r["session_name"] or r["label"]
            lines.append(f"\n<b>{when}</b> {ampm(r['start_time'])}  {esc(what)}\n{esc(sites.get(r['site_id'], ''))}")
            buttons.append([{"text": f"✖️ Stop: {when} {ampm(r['start_time'])} {what}"[:60],
                             "callback_data": f"stop:{r['id']}"}])
        buttons.append([{"text": BTN_UPCOMING, "callback_data": "up"}, {"text": BTN_BOOK, "callback_data": "book"}])
        return self._show(chat_id, message_id, "\n".join(lines), {"inline_keyboard": buttons})

    def _confirm_stop(self, chat_id: int, message_id, arg: str):
        r = self._own_rule(self._me(chat_id), arg)
        if not r:
            return self._mine(chat_id, message_id)
        what = r["session_name"] or r["label"]
        return self._show(chat_id, message_id,
                          f"Stop booking <b>{esc(what)}</b>?\n\nAnything already booked stays booked. Cancel those "
                          f"in the studio's app.",
                          {"inline_keyboard": [[{"text": "Yes, stop it", "callback_data": f"stop!:{r['id']}"},
                                                {"text": "No, keep it", "callback_data": "mine"}]]})

    def _do_stop(self, chat_id: int, message_id, arg: str):
        m = self._me(chat_id)
        r = self._own_rule(m, arg)
        if r:
            self.db.remove_rule_member(r["id"], m["id"])
            self._admin_alert(f"{m['name']} stopped “{r['session_name'] or r['label']}” (Telegram).")
        return self._mine(chat_id, message_id)

    # -- settings
    def _settings(self, chat_id: int, message_id):
        m = self._me(chat_id)
        rows = [[{"text": "⏸ Pause all my bookings" if m["enabled"] else "▶️ Resume my bookings",
                  "callback_data": "pause"}],
                [{"text": "🎟 My class packs", "callback_data": "packs"}],
                [{"text": "🔑 Change my studio password", "callback_data": "pw"}],
                [{"text": "🗑 Leave Pilates Bot", "callback_data": "del"}]]
        state = "Bookings are <b>on</b>." if m["enabled"] else "⏸ Bookings are <b>paused</b>."
        return self._show(chat_id, message_id,
                          f"<b>Settings</b>\nSigned in to the studio as {esc(m['email'])}.\n{state}",
                          {"inline_keyboard": rows})

    def _toggle_pause(self, chat_id: int, message_id):
        m = self._me(chat_id)
        self.db.set_member_enabled(m["id"], not m["enabled"])
        self._admin_alert(f"{m['name']} {'paused' if m['enabled'] else 'resumed'} their bookings (Telegram).")
        return self._settings(chat_id, message_id)

    def _ask_new_password(self, chat_id: int, message_id):
        self._chat(chat_id).update(step="newpw", at=time.monotonic())
        return self._show(chat_id, message_id, "Type your new studio password. I'll delete the message straight "
                                               "away and check it with the studio. (Or /cancel.)")

    def _packs(self, chat_id: int, message_id):
        m = self._me(chat_id)
        self._show(chat_id, message_id, "Checking with the studio…")
        back = {"inline_keyboard": [[{"text": "‹ Settings", "callback_data": "set"}]]}
        try:
            packs = [p for p in self.engine.find_packs(m) if isinstance(p, dict)]
        except (HapanaError, ValueError):
            return self._show(chat_id, message_id, "I couldn't load your class packs just now.", back)
        if not packs:
            return self._show(chat_id, message_id, "No class packs or memberships found on your studio account.", back)
        lines = ["<b>Your class packs</b>"] + [f"• {esc(describe_pack(p))}" for p in packs]
        return self._show(chat_id, message_id, "\n".join(lines), back)

    def _confirm_delete(self, chat_id: int, message_id):
        m = self._me(chat_id)
        if not self.db.joined_by_invite(m["id"]):
            return self._show(chat_id, message_id,
                              "Disconnect this chat? The bot keeps booking your classes as before; you just won't "
                              "manage them from Telegram any more.",
                              {"inline_keyboard": [[{"text": "Yes, disconnect", "callback_data": "del!"},
                                                    {"text": "No", "callback_data": "set"}]]})
        return self._show(chat_id, message_id,
                          "Leave Pilates Bot? This removes your studio login and all your regular classes from the "
                          "bot. Classes already booked stay booked.",
                          {"inline_keyboard": [[{"text": "Yes, remove me", "callback_data": "del!"},
                                                {"text": "No", "callback_data": "set"}]]})

    def _do_delete(self, chat_id: int, message_id):
        m = self._me(chat_id)
        if not self.db.joined_by_invite(m["id"]):
            # Someone the admin added (e.g. the admin's wife): only unlink Telegram, never delete them.
            self.db.set_member_telegram(m["id"], "")
            self._state.pop(chat_id, None)
            self._admin_alert(f"{m['name']} disconnected Telegram.")
            self._show(chat_id, message_id, "Disconnected. Your classes are still booked as usual. 👋")
            return self.send(chat_id, "You can delete this chat now.", NO_MENU)
        for r in self.db.rules_for_member(m["id"]):
            self.db.remove_rule_member(r["id"], m["id"])
        self.db.delete_member(m["id"])
        self.engine.forget_login(m["id"])
        self._state.pop(chat_id, None)
        self._admin_alert(f"{m['name']} removed themselves (Telegram).")
        self._show(chat_id, message_id, "Done. Your details have been removed. Bye! 👋")
        return self.send(chat_id, "You can delete this chat now.", NO_MENU)
