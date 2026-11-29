"""A friend's whole journey, end to end, with a fake studio that gives every person their own login.

Checks at each step that the studio is called with the *friend's own* token (never Emaly's), that
only the friend is booked, and that each person only hears about their own classes.
Run from pilates_bot/: python -m pytest tests
"""
import importlib
import re
from datetime import timedelta
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from app.db import BELCO
from app.hapana import Auth, BookingResult, HapanaError
from app.telegram import BTN_BOOK, BTN_MINE, BTN_SETTINGS, BTN_UPCOMING
from tests.test_telegram import FRIEND, WIFE_PHONE, FakeTelegram, say, tap

PASSWORDS = {"wife@x": "wifepw", "sarah@x": "sarahpw"}


class Studio:
    """Each login gets its own token. Every call records which person's token it carried."""

    def __init__(self, world):
        self.world = world

    def login(self, email, password):
        if PASSWORDS.get(email) != password:
            raise HapanaError("Login failed: wrong password", retryable=False)
        return Auth("sec", f"token-{email}", f"client-{email}", None)

    def _who(self, auth):
        assert auth.access_token == f"token-{auth.client_id[len('client-'):]}"   # token and client id match
        return auth.client_id[len("client-"):]

    def list_sessions(self, auth, site, start, end):
        who = self._who(auth)
        self.world["calls"].append(("list_sessions", who))
        out = []
        for s in self.world["sessions"]:
            if site == BELCO and start.isoformat() <= s["sessionDate"] <= end.isoformat():
                s = dict(s)
                s["bookingStatus"] = "booked" if (who, s["sessionID"]) in self.world["booked"] else ""
                out.append(s)
        return out

    def valid_credits(self, auth, site, s):
        who = self._who(auth)
        self.world["calls"].append(("valid_credits", who))
        return [{"packageSubscriptionID": f"pack-{who}", "packageName": "10 pack", "packageType": "sessionPackage",
                 "creditsRemaining": 5}]

    def client_packages(self, auth):
        who = self._who(auth)
        self.world["calls"].append(("client_packages", who))
        return [{"packageSubscriptionID": f"pack-{who}", "packageName": f"{who}'s 10 pack", "creditsRemaining": 5}]

    def checkout(self, auth, s, site, pack):
        who = self._who(auth)
        assert pack == f"pack-{who}", "paid with someone else's pack"
        self.world["calls"].append(("checkout", who))
        self.world["booked"].add((who, s["sessionID"]))
        return BookingResult(True, "Booked")


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PB_TELEGRAM_BOT_TOKEN", "123:fake")
    from app import config, main
    importlib.reload(config)
    importlib.reload(main)
    admin_app, _, _, _ = main.build()
    bot = admin_app.state.telegram
    tg = FakeTelegram()
    bot.api = tg
    engine = bot.engine
    today = engine.today()
    w = {"calls": [], "booked": set(), "sessions": [
        {"sessionID": "MON", "sessionName": "Reformer", "sessionDate": (today + timedelta(days=1)).isoformat(),
         "startTime": "18:00:00", "sessionStatus": "open", "creditsRequired": 1},
        {"sessionID": "WEEKLY", "sessionName": "Stretch", "sessionDate": (today + timedelta(days=9)).isoformat(),
         "startTime": "19:00:00", "sessionStatus": "open", "creditsRequired": 1},
    ]}
    engine.client_factory = lambda: Studio(w)
    engine.notifier.alert = lambda title, msg: w.setdefault("alerts", []).append(msg)
    admin = TestClient(admin_app, headers={"X-Ingress-Path": "/ingress"})
    admin.post("/members/save", data={"name": "Emaly", "email": "wife@x", "password": "wifepw", "enabled": "1"})
    w.update(admin=admin, bot=bot, tg=tg, engine=engine, db=engine.db, today=today)
    return w


def calls_by(w, who):
    return [c for c, person in w["calls"] if person == who]


def join_friend(w):
    r = w["admin"].post("/invites/new", data={"note": "Sarah"}, follow_redirects=False)
    link = unquote(re.search(r"link=([^&]+)", r.headers["location"]).group(1))
    token = link.split("start=", 1)[1]
    say(w, FRIEND, f"/start {token}")
    say(w, FRIEND, "sarah@x")
    say(w, FRIEND, "sarahpw")
    return w["db"].member_by_telegram(FRIEND)


def open_day(w, days_ahead):
    say(w, FRIEND, BTN_BOOK)
    tap(w, FRIEND, w["tg"].button(FRIEND, "Belconnen"))
    d = w["today"] + timedelta(days=days_ahead)
    if days_ahead >= 7:
        tap(w, FRIEND, w["tg"].button(FRIEND, "Later"))
    label = "Tomorrow" if days_ahead == 1 else f"{['Mon','Tue','Wed','Thu','Fri','Sat','Sun'][d.weekday()]} {d.day}"
    tap(w, FRIEND, w["tg"].button(FRIEND, label))
    return d


def test_the_whole_friend_journey_uses_only_the_friends_login(world):
    w = world
    sarah = join_friend(w)
    assert sarah and sarah["name"] == "Sarah"
    assert "You're all set" in " ".join(p["text"] for p in w["tg"].sent(FRIEND))

    # Browsing the timetable: fetched with Sarah's login, not Emaly's.
    w["calls"].clear()
    open_day(w, 1)
    assert calls_by(w, "sarah@x") == ["list_sessions"] and not calls_by(w, "wife@x")

    # Booking once: Sarah's login, Sarah's pack, only Sarah booked.
    tap(w, FRIEND, w["tg"].button(FRIEND, "Reformer"))
    tap(w, FRIEND, w["tg"].button(FRIEND, "Just this once"))
    assert ("sarah@x", "MON") in w["booked"] and ("wife@x", "MON") not in w["booked"]
    assert not calls_by(w, "wife@x")
    assert "✅" in w["tg"].last_text(FRIEND)

    # Her class packs: her own account.
    w["calls"].clear()
    say(w, FRIEND, BTN_SETTINGS)
    tap(w, FRIEND, w["tg"].button(FRIEND, "class packs"))
    assert "sarah@x's 10 pack" in w["tg"].last_text(FRIEND) and calls_by(w, "sarah@x") == ["client_packages"]

    # Every week on a class that isn't open yet: nothing booked now.
    open_day(w, 9)
    tap(w, FRIEND, w["tg"].button(FRIEND, "Stretch"))
    tap(w, FRIEND, w["tg"].button(FRIEND, "Every week"))
    assert ("sarah@x", "WEEKLY") not in w["booked"]
    assert "every week" in w["tg"].last_text(FRIEND).lower()

    # Emaly has her own weekly booking for the same class (set up by the admin).
    emaly = w["db"].member_by_email("wife@x")
    weekly = w["db"].rules_for_member(sarah["id"])[-1]
    w["db"].add_rule_members(weekly["id"], [emaly["id"]])
    w["db"].set_member_telegram(emaly["id"], str(WIFE_PHONE))

    # The nightly run for that day: each person logs in as themselves and pays with their own pack.
    w["calls"].clear()
    friend_msgs, wife_msgs = len(w["tg"].sent(FRIEND)), len(w["tg"].sent(WIFE_PHONE))
    d = w["today"] + timedelta(days=9)
    _, outcomes = w["engine"].run([d], "scheduled")
    assert sorted((o.member_name, o.status) for o in outcomes) == [("Emaly", "booked"), ("Sarah", "booked")]
    assert {("sarah@x", "WEEKLY"), ("wife@x", "WEEKLY")} <= w["booked"]
    assert calls_by(w, "sarah@x").count("checkout") == 1 and calls_by(w, "wife@x").count("checkout") == 1

    # Each person only hears about their own booking.
    to_friend = " ".join(p["text"] for p in w["tg"].sent(FRIEND)[friend_msgs:])
    to_wife = " ".join(p["text"] for p in w["tg"].sent(WIFE_PHONE)[wife_msgs:])
    assert "Stretch" in to_friend and "Emaly" not in to_friend
    assert "Stretch" in to_wife and "Sarah" not in to_wife

    # Her schedule and weekly list only show her own classes.
    say(w, FRIEND, BTN_UPCOMING)
    assert "Emaly" not in w["tg"].last_text(FRIEND)
    say(w, FRIEND, BTN_MINE)
    assert "Stretch" in w["tg"].last_text(FRIEND)

    # Stopping her weekly booking leaves Emaly's alone.
    tap(w, FRIEND, w["tg"].button(FRIEND, "Stop"))
    tap(w, FRIEND, w["tg"].button(FRIEND, "Yes, stop it"))
    assert w["db"].rule(weekly["id"]) and w["db"].rule_member_ids(weekly["id"]) == {emaly["id"]}


def test_a_button_on_an_older_class_list_never_books_the_wrong_class(world):
    w = world
    join_friend(w)
    open_day(w, 1)                                   # list A: tomorrow's classes
    old_button = w["tg"].button(FRIEND, "Reformer")
    open_day(w, 9)                                   # list B: a different day, sent as a new message
    tap(w, FRIEND, old_button)                       # she scrolls up and taps a class on list A
    assert "out of date" in w["tg"].last_text(FRIEND)
    assert not [c for c, _ in w["calls"] if c == "checkout"]


def test_friend_booking_never_switches_on_a_paused_booking(world):
    w = world
    emaly = w["db"].member_by_email("wife@x")
    d = w["today"] + timedelta(days=1)
    paused = w["db"].save_rule(None, [emaly["id"]], label="Emaly Mon", site_id=BELCO, weekday=d.weekday(),
                               start_time="18:00", session_name="Reformer", instructor="", session_id="MON",
                               enabled=0, on_date="")
    join_friend(w)
    open_day(w, 1)
    tap(w, FRIEND, w["tg"].button(FRIEND, "Reformer"))
    tap(w, FRIEND, w["tg"].button(FRIEND, "Every week"))
    assert not w["db"].rule(paused)["enabled"]                 # Emaly's paused booking stays paused
    assert ("wife@x", "MON") not in w["booked"] and ("sarah@x", "MON") in w["booked"]


def test_new_weekly_booking_explains_the_week_it_was_too_late_for(world):
    w = world
    sarah = join_friend(w)
    d = w["today"] + timedelta(days=2)               # this week's booking already opened 5 days ago
    w["db"].save_rule(None, [sarah["id"]], label="new", site_id=BELCO, weekday=d.weekday(), start_time="07:00",
                      session_name="Barre", instructor="", session_id="", enabled=1, on_date="")
    say(w, FRIEND, BTN_UPCOMING)
    text = w["tg"].last_text(FRIEND)
    assert "Added after booking opened" in text and "Tap below to book it now" in text
    assert w["tg"].button(FRIEND, "See classes on").startswith("day:")


def test_long_schedule_still_sends(world):
    w = world
    sarah = join_friend(w)
    for i in range(30):
        w["db"].save_rule(None, [sarah["id"]], label=f"c{i}", site_id=BELCO, weekday=i % 7, start_time=f"{6 + i % 12:02d}:00",
                          session_name="A class with quite a long name " * 2, instructor="", session_id="",
                          enabled=1, on_date="")
    say(w, FRIEND, BTN_UPCOMING)
    last = w["tg"].last(FRIEND)
    assert len(last["text"]) <= 4096 and last["text"].count("<b>") == last["text"].count("</b>")


def test_wrong_password_at_join_never_saves_anything(world):
    w = world
    r = w["admin"].post("/invites/new", data={"note": "Sarah"}, follow_redirects=False)
    token = unquote(re.search(r"link=([^&]+)", r.headers["location"]).group(1)).split("start=", 1)[1]
    say(w, FRIEND, f"/start {token}")
    say(w, FRIEND, "sarah@x")
    say(w, FRIEND, "wrong")
    assert w["db"].member_by_email("sarah@x") is None
    assert "didn't accept" in w["tg"].last_text(FRIEND)
    say(w, FRIEND, "sarah@x")
    say(w, FRIEND, "sarahpw")
    assert w["db"].member_by_email("sarah@x") is not None
