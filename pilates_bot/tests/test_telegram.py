"""Telegram bot: join by invite, tap-to-book, skip, stop, settings, and the security rules.

Uses a fake Telegram API and a fake studio, so nothing real is contacted.
Run from pilates_bot/: python -m pytest tests
"""
import gc
import importlib
import re
from datetime import timedelta
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from app.db import BELCO
from app.hapana import Auth, BookingResult, HapanaError
from app.telegram import BTN_BOOK, BTN_MINE, BTN_SETTINGS, BTN_UPCOMING, TelegramBot

FRIEND = 1001
STRANGER = 2002
WIFE_PHONE = 3003


class FakeStudio:
    def __init__(self, world):
        self.world = world

    def login(self, e, p):
        if p == "bad":
            raise HapanaError("Login failed: wrong password", retryable=False)
        if p == "down":
            raise HapanaError("Network error: Timeout", retryable=True)
        return Auth("s", "t", e, None)

    def list_sessions(self, a, site, s, e):
        return [dict(x) for x in self.world["sessions"] if site == BELCO]

    def valid_credits(self, a, site, s):
        return [{"packageSubscriptionID": "M-1", "packageName": "Unlimited", "packageType": "membership",
                 "creditsRemaining": 9999}]

    def client_packages(self, a):
        return self.valid_credits(a, None, None)

    def checkout(self, a, s, site, pkg):
        self.world["checkouts"].append((a.client_id, s["sessionID"], s["sessionDate"]))
        return BookingResult(True, "ok")


class FakeTelegram:
    """Records every call; message ids count up so edits can be checked."""

    def __init__(self):
        self.calls = []
        self.next_id = 100

    def call(self, method, **p):
        self.calls.append((method, p))
        if method == "getMe":
            return {"username": "test_pilates_bot"}
        if method in ("sendMessage", "editMessageText"):
            self.next_id += 1
            return {"message_id": self.next_id}
        return True

    def sent(self, chat_id=None):
        return [p for m, p in self.calls if m in ("sendMessage", "editMessageText")
                and (chat_id is None or str(p["chat_id"]) == str(chat_id))]

    def last(self, chat_id):
        return self.sent(chat_id)[-1]

    def last_text(self, chat_id):
        return self.last(chat_id)["text"]

    def buttons(self, chat_id):
        markup = self.last(chat_id).get("reply_markup") or {}
        return [b for row in markup.get("inline_keyboard", []) for b in row]

    def button(self, chat_id, label_part):
        for b in self.buttons(chat_id):
            if label_part in b["text"]:
                return b["callback_data"]
        raise AssertionError(f"No button with {label_part!r} in {[b['text'] for b in self.buttons(chat_id)]}")

    def deleted(self):
        return [p["message_id"] for m, p in self.calls if m == "deleteMessage"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PB_TELEGRAM_BOT_TOKEN", "123:fake")
    from app import config, main
    importlib.reload(config)
    importlib.reload(main)
    admin_app, sched, portal_app, settings = main.build()
    bot: TelegramBot = admin_app.state.telegram
    assert bot is not None
    fake_tg = FakeTelegram()
    bot.api = fake_tg
    engine = bot.engine
    today = engine.today()
    world = {"checkouts": [], "sessions": [
        {"sessionID": "S-OPEN", "sessionName": "Reformer Pilates", "sessionDate": (today + timedelta(days=1)).isoformat(),
         "startTime": "18:00:00", "sessionStatus": "open", "bookingStatus": ""},
        {"sessionID": "S-LATER", "sessionName": "Yin Yoga", "sessionDate": (today + timedelta(days=10)).isoformat(),
         "startTime": "19:20:00", "sessionStatus": "open", "bookingStatus": ""},
    ]}
    engine.client_factory = lambda: FakeStudio(world)
    alerts = []
    engine.notifier.alert = lambda title, msg: alerts.append(msg)
    admin = TestClient(admin_app, headers={"X-Ingress-Path": "/ingress"})
    admin.post("/members/save", data={"name": "Wife", "email": "wife@x", "password": "pw", "enabled": "1"})
    return dict(admin=admin, bot=bot, tg=fake_tg, engine=engine, db=engine.db, world=world, today=today,
                alerts=alerts)


_uid = [0]


def say(env, chat_id, text, first_name="Sarah"):
    _uid[0] += 1
    env["bot"].handle({"update_id": _uid[0], "message": {
        "message_id": 5000 + _uid[0], "text": text, "chat": {"id": chat_id, "type": "private"},
        "from": {"id": chat_id, "first_name": first_name}}})
    return 5000 + _uid[0]


def tap(env, chat_id, data):
    _uid[0] += 1
    env["bot"].handle({"update_id": _uid[0], "callback_query": {
        "id": f"cq{_uid[0]}", "data": data, "from": {"id": chat_id},
        "message": {"message_id": 42, "chat": {"id": chat_id, "type": "private"}}}})


def invite(env, note="Sarah"):
    r = env["admin"].post("/invites/new", data={"note": note}, follow_redirects=False)
    link = unquote(re.search(r"link=([^&#]+)", r.headers["location"]).group(1))
    assert link.startswith("https://t.me/test_pilates_bot?start=")
    return link.split("start=", 1)[1]


def join(env, chat_id=FRIEND, email="sarah@x", pw="pw"):
    token = invite(env)
    say(env, chat_id, f"/start {token}")
    say(env, chat_id, email)
    pw_msg = say(env, chat_id, pw)
    return token, pw_msg


# ------------------------------------------------------------------ joining
def test_friend_joins_with_invite_and_password_is_deleted(env):
    token, pw_msg = join(env)
    m = env["db"].member_by_telegram(FRIEND)
    assert m and m["email"] == "sarah@x" and m["name"] == "Sarah"
    assert m["password_enc"] != "pw"                       # stored encrypted
    assert env["bot"].vault.decrypt(m["password_enc"]) == "pw"
    assert pw_msg in env["tg"].deleted()                    # password message removed from the chat
    assert any("You're all set" in s["text"] for s in env["tg"].sent(FRIEND))
    assert any("joined via Telegram" in a for a in env["alerts"])
    # The invite is single use.
    say(env, STRANGER, f"/start {token}")
    assert "expired or was already used" in env["tg"].last_text(STRANGER)
    assert env["db"].member_by_telegram(STRANGER) is None


def test_password_never_appears_in_bot_replies(env):
    join(env, pw="Sup3r-Secret!")
    assert all("Sup3r-Secret!" not in s["text"] for s in env["tg"].sent())


def test_wrong_password_locks_invite_after_5(env):
    token = invite(env)
    say(env, FRIEND, f"/start {token}")
    for _ in range(5):
        say(env, FRIEND, "sarah@x")
        say(env, FRIEND, "bad")
    assert "locked" in env["tg"].last_text(FRIEND)
    assert env["db"].invite(token) is None
    assert env["db"].member_by_telegram(FRIEND) is None


def test_studio_down_does_not_count_against_invite(env):
    token = invite(env)
    say(env, FRIEND, f"/start {token}")
    say(env, FRIEND, "sarah@x")
    for _ in range(6):
        say(env, FRIEND, "down")
    assert env["db"].invite(token)["failures"] == 0
    say(env, FRIEND, "pw")
    assert env["db"].member_by_telegram(FRIEND)


def test_existing_email_rejected(env):
    token = invite(env)
    say(env, FRIEND, f"/start {token}")
    say(env, FRIEND, "WIFE@x")
    assert "already set up" in env["tg"].last_text(FRIEND)
    assert env["db"].member_by_telegram(FRIEND) is None


def test_menu_button_during_password_step_is_not_used_as_password(env):
    token = invite(env)
    say(env, FRIEND, f"/start {token}")
    say(env, FRIEND, "sarah@x")
    say(env, FRIEND, BTN_BOOK)
    assert env["db"].member_by_telegram(FRIEND) is None
    assert env["db"].invite(token)["failures"] == 0


# ----------------------------------------------------------------- security
def test_strangers_get_nothing(env):
    say(env, STRANGER, "hello")
    assert "private booking bot" in env["tg"].last_text(STRANGER)
    say(env, STRANGER, BTN_BOOK)
    assert "private booking bot" in env["tg"].last_text(STRANGER)
    say(env, STRANGER, "/start not-a-real-token")
    assert "expired" in env["tg"].last_text(STRANGER)
    tap(env, STRANGER, "book")
    assert "isn't connected" in env["tg"].last_text(STRANGER)
    tap(env, STRANGER, "del!")
    assert env["db"].member_by_email("wife@x")  # nothing happened to anyone


def test_group_chats_are_left_and_ignored(env):
    token = invite(env)
    env["bot"].handle({"update_id": 1, "message": {"message_id": 1, "text": f"/start {token}",
                                                   "chat": {"id": -55, "type": "group"}, "from": {"id": 9}}})
    assert ("leaveChat", {"chat_id": -55}) in env["tg"].calls
    assert env["db"].invite(token)  # invite not used up
    assert not env["tg"].sent(-55)


def test_friend_cannot_touch_others_rules(env):
    db = env["db"]
    wife = db.member_by_email("wife@x")
    rule_id = db.save_rule(None, [wife["id"]], label="Wife's class", site_id=BELCO, weekday=1, start_time="06:00",
                           session_name="Reformer", instructor="", session_id="X", enabled=1, on_date="")
    join(env)
    tap(env, FRIEND, f"stop!:{rule_id}")
    tap(env, FRIEND, f"skip:{rule_id},{env['today'] + timedelta(days=1):%Y%m%d}")
    assert db.rule_member_ids(rule_id) == {wife["id"]}
    assert not db.skips_between("2000-01-01", "2999-01-01")


def test_tampered_class_button_does_nothing(env):
    join(env)
    tap(env, FRIEND, "once:999")
    tap(env, FRIEND, "week:abc")
    assert env["world"]["checkouts"] == []
    assert not env["db"].rules_for_member(env["db"].member_by_telegram(FRIEND)["id"])


# ------------------------------------------------------------------ booking
def open_class(env, chat_id, name):
    say(env, chat_id, BTN_BOOK)
    site_cb = env["tg"].button(chat_id, "Belconnen")       # two studios: pick one first
    tap(env, chat_id, site_cb)
    if "Reformer" in name:
        tap(env, chat_id, env["tg"].button(chat_id, "Tomorrow"))
    else:  # Yin Yoga is 10 days out: on the second page of days
        tap(env, chat_id, env["tg"].button(chat_id, "Later"))
        d = env["today"] + timedelta(days=10)
        tap(env, chat_id, env["tg"].button(chat_id, f"{['Mon','Tue','Wed','Thu','Fri','Sat','Sun'][d.weekday()]} {d.day}"))
    tap(env, chat_id, env["tg"].button(chat_id, name))


def test_book_open_class_just_this_one(env):
    join(env)
    open_class(env, FRIEND, "Reformer Pilates")
    assert "Booking is open" in env["tg"].last_text(FRIEND)
    tap(env, FRIEND, env["tg"].button(FRIEND, "Just this once"))
    assert env["world"]["checkouts"] == [("sarah@x", "S-OPEN", (env["today"] + timedelta(days=1)).isoformat())]
    assert "✅" in env["tg"].last_text(FRIEND)
    assert any("Sarah (Telegram) added" in a and "Booked" in a for a in env["alerts"])
    # The reply is the result: no second "booked" message on top of it.
    assert not [p for m, p in env["tg"].calls if m == "sendMessage" and "Booked" in p["text"]]


def test_book_later_class_every_week(env):
    join(env)
    open_class(env, FRIEND, "Yin Yoga")
    assert "Booking opens" in env["tg"].last_text(FRIEND)
    tap(env, FRIEND, env["tg"].button(FRIEND, "Every week"))
    assert env["world"]["checkouts"] == []  # not open yet: booked by the nightly run
    rules = env["db"].rules_for_member(env["db"].member_by_telegram(FRIEND)["id"])
    assert len(rules) == 1 and rules[0]["on_date"] == "" and rules[0]["session_name"] == "Yin Yoga"
    say(env, FRIEND, BTN_MINE)
    assert "Yin Yoga" in env["tg"].last_text(FRIEND)


def test_booking_only_books_the_friend(env):
    db = env["db"]
    wife = db.member_by_email("wife@x")
    d = env["today"] + timedelta(days=1)
    db.save_rule(None, [wife["id"]], label="Wife reformer", site_id=BELCO, weekday=d.weekday(), start_time="18:00",
                 session_name="Reformer Pilates", instructor="", session_id="S-OPEN", enabled=1, on_date="")
    join(env)
    open_class(env, FRIEND, "Reformer Pilates")
    tap(env, FRIEND, env["tg"].button(FRIEND, "Just this once"))
    assert [c[0] for c in env["world"]["checkouts"]] == ["sarah@x"]


def test_upcoming_skip_and_unskip(env):
    join(env)
    open_class(env, FRIEND, "Yin Yoga")
    tap(env, FRIEND, env["tg"].button(FRIEND, "Every week"))
    say(env, FRIEND, BTN_UPCOMING)
    assert "Yin Yoga" in env["tg"].last_text(FRIEND)
    tap(env, FRIEND, env["tg"].button(FRIEND, "Skip"))
    assert "Skipping" in env["tg"].last_text(FRIEND)
    assert len(env["db"].skips_between("2000-01-01", "2999-01-01")) == 1
    tap(env, FRIEND, env["tg"].button(FRIEND, "Un-skip"))
    assert not env["db"].skips_between("2000-01-01", "2999-01-01")


def test_stop_regular_class_asks_first(env):
    join(env)
    open_class(env, FRIEND, "Yin Yoga")
    tap(env, FRIEND, env["tg"].button(FRIEND, "Every week"))
    say(env, FRIEND, BTN_MINE)
    tap(env, FRIEND, env["tg"].button(FRIEND, "Stop"))
    assert "Stop booking" in env["tg"].last_text(FRIEND)
    tap(env, FRIEND, env["tg"].button(FRIEND, "Yes, stop it"))
    assert not env["db"].rules_for_member(env["db"].member_by_telegram(FRIEND)["id"])


# ----------------------------------------------------------------- settings
def test_pause_blocks_booking(env):
    join(env)
    say(env, FRIEND, BTN_SETTINGS)
    tap(env, FRIEND, env["tg"].button(FRIEND, "Pause"))
    assert not env["db"].member_by_telegram(FRIEND)["enabled"]
    say(env, FRIEND, BTN_BOOK)
    assert "paused" in env["tg"].last_text(FRIEND)
    tap(env, FRIEND, "once:1.0")
    assert env["world"]["checkouts"] == []
    say(env, FRIEND, BTN_BOOK)
    tap(env, FRIEND, env["tg"].button(FRIEND, "Resume"))
    assert env["db"].member_by_telegram(FRIEND)["enabled"]


def test_change_password(env):
    join(env)
    say(env, FRIEND, BTN_SETTINGS)
    tap(env, FRIEND, env["tg"].button(FRIEND, "Change my studio password"))
    bad = say(env, FRIEND, "bad")
    assert "didn't accept" in env["tg"].last_text(FRIEND) and bad in env["tg"].deleted()
    good = say(env, FRIEND, "newpw")
    m = env["db"].member_by_telegram(FRIEND)
    assert env["bot"].vault.decrypt(m["password_enc"]) == "newpw" and good in env["tg"].deleted()


def test_friend_can_delete_themselves(env):
    join(env)
    say(env, FRIEND, BTN_SETTINGS)
    tap(env, FRIEND, env["tg"].button(FRIEND, "Leave"))
    tap(env, FRIEND, env["tg"].button(FRIEND, "Yes, remove me"))
    assert env["db"].member_by_email("sarah@x") is None


# --------------------------------------------- connecting an existing person
def connect_wife(env):
    wife = env["db"].member_by_email("wife@x")
    r = env["admin"].post(f"/members/{wife['id']}/telegram-link", follow_redirects=False)
    link = unquote(re.search(r"link=([^&#]+)", r.headers["location"]).group(1))
    token = link.split("start=", 1)[1]
    say(env, WIFE_PHONE, f"/start {token}")
    return wife, token


def test_connect_existing_person_without_password(env):
    wife, token = connect_wife(env)
    assert env["db"].member_by_telegram(WIFE_PHONE)["id"] == wife["id"]
    assert "Wife" in env["tg"].sent(WIFE_PHONE)[0]["text"]
    assert not env["tg"].deleted()  # never asked for a password
    say(env, STRANGER, f"/start {token}")  # single use
    assert env["db"].member_by_telegram(STRANGER) is None
    # The admin page shows it connected, and can disconnect it.
    assert "connected" in env["admin"].get("/members").text
    env["admin"].post(f"/members/{wife['id']}/telegram-disconnect")
    assert env["db"].member_by_telegram(WIFE_PHONE) is None


def test_link_invite_is_not_a_portal_signup(env, tmp_path):
    wife = env["db"].member_by_email("wife@x")
    r = env["admin"].post(f"/members/{wife['id']}/telegram-link", follow_redirects=False)
    token = unquote(re.search(r"link=([^&#]+)", r.headers["location"]).group(1)).split("start=", 1)[1]
    from app.portal import create_portal_app
    bot = env["bot"]
    portal = TestClient(create_portal_app(env["db"], bot.vault, bot.settings, env["engine"], bot.notifier))
    assert portal.get(f"/join/{token}").status_code == 404


def test_leave_only_disconnects_admin_added_person(env):
    wife, _ = connect_wife(env)
    say(env, WIFE_PHONE, BTN_SETTINGS)
    tap(env, WIFE_PHONE, env["tg"].button(WIFE_PHONE, "Leave"))
    assert "Disconnect this chat" in env["tg"].last_text(WIFE_PHONE)
    tap(env, WIFE_PHONE, env["tg"].button(WIFE_PHONE, "Yes, disconnect"))
    assert env["db"].member(wife["id"]) is not None          # still there, still booking
    assert env["db"].member_by_telegram(WIFE_PHONE) is None


def test_one_chat_one_person(env):
    join(env)  # FRIEND chat -> Sarah
    wife = env["db"].member_by_email("wife@x")
    r = env["admin"].post(f"/members/{wife['id']}/telegram-link", follow_redirects=False)
    token = unquote(re.search(r"link=([^&#]+)", r.headers["location"]).group(1)).split("start=", 1)[1]
    say(env, FRIEND, f"/start {token}")
    assert env["db"].member_by_telegram(FRIEND)["id"] == wife["id"]
    assert env["db"].member_by_email("sarah@x")["telegram_chat_id"] == ""


# ------------------------------------------------------------ notifications
def test_booking_results_sent_to_friend_on_telegram(env):
    from app.engine import Outcome
    join(env)
    m = env["db"].member_by_telegram(FRIEND)
    env["engine"].notifier.run_report([Outcome(m["id"], "Sarah", "booked", "ok", "Reformer <Pilates>", "2026-12-01",
                                               "18:00")], "scheduled")
    text = env["tg"].last_text(FRIEND)
    assert "Booked" in text and "&lt;Pilates&gt;" in text  # HTML-escaped
    wife = env["db"].member_by_email("wife@x")
    env["engine"].notifier.run_report([Outcome(wife["id"], "Wife", "booked", "ok", "Yin", "2026-12-01", "19:00")],
                                      "scheduled")
    assert "Yin" not in env["tg"].last_text(FRIEND)  # never someone else's results


def test_bot_off_without_token(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("PB_TELEGRAM_BOT_TOKEN", raising=False)
    from app import config, main
    importlib.reload(config)
    importlib.reload(main)
    admin_app, *_ = main.build()
    assert admin_app.state.telegram is None
    admin = TestClient(admin_app, headers={"X-Ingress-Path": "/ingress"})
    r = admin.post("/invites/new", data={"note": "x"}, follow_redirects=False)
    assert "err=" in r.headers["location"]
    gc.collect()


# ------------------------------------------------- times and the missed label
def test_times_are_12_hour(env):
    join(env)
    open_class(env, FRIEND, "Reformer Pilates")
    assert "6:00pm" in env["tg"].last_text(FRIEND) and "18:00" not in env["tg"].last_text(FRIEND)
    tap(env, FRIEND, env["tg"].button(FRIEND, "Every week"))
    say(env, FRIEND, BTN_MINE)
    assert "6:00pm" in env["tg"].last_text(FRIEND)


def test_class_not_on_timetable_says_not_booked(env):
    """The studio moved a class (9:30 -> 9:10): the bot couldn't book it. Say so, don't say 'Booking soon'."""
    join(env)
    db = env["db"]
    m = db.member_by_telegram(FRIEND)
    d = env["today"] + timedelta(days=2)   # booking opened for this day 5 days ago
    db.save_rule(None, [m["id"]], label="Sat Reformer 09:30", site_id=BELCO, weekday=d.weekday(),
                 start_time="09:30", session_name="Reformer", instructor="", session_id="OLD", enabled=1, on_date="")
    db.x("UPDATE rules SET created_at='' WHERE label='Sat Reformer 09:30'")   # set up weeks ago
    say(env, FRIEND, BTN_UPCOMING)
    text = env["tg"].last_text(FRIEND)
    assert "Not booked" in text and "9:30am" in text and "Booking soon" not in text and "paused" not in text
    assert env["tg"].button(FRIEND, "See classes on").startswith("day:")


def test_screens_explain_themselves_and_link_to_each_other(env):
    join(env)
    open_class(env, FRIEND, "Yin Yoga")
    tap(env, FRIEND, env["tg"].button(FRIEND, "Every week"))
    say(env, FRIEND, BTN_UPCOMING)
    assert "My schedule" in env["tg"].last_text(FRIEND) and "next 2 weeks" in env["tg"].last_text(FRIEND)
    tap(env, FRIEND, env["tg"].button(FRIEND, "Weekly bookings"))
    text = env["tg"].last_text(FRIEND)
    assert "Weekly bookings" in text and "every" in text.lower() and "Yin Yoga" in text
    assert env["tg"].button(FRIEND, "My schedule") == "up"
    tap(env, FRIEND, env["tg"].button(FRIEND, "Add a class"))
    assert "Add a class" in env["tg"].last_text(FRIEND)


def test_old_button_labels_still_work_and_swap_the_keyboard(env):
    join(env)
    before = len(env["tg"].sent(FRIEND))
    say(env, FRIEND, "⭐ My classes")
    new = env["tg"].sent(FRIEND)[before:]
    assert any("renamed" in p["text"] and p["reply_markup"]["keyboard"][1][0]["text"] == BTN_MINE for p in new)
    assert "Weekly bookings" in env["tg"].last_text(FRIEND)
    say(env, FRIEND, "🗓 Coming up")
    assert "My schedule" in env["tg"].last_text(FRIEND)
