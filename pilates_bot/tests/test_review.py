"""Fixes from the full review (v2.6): full / not-eligible / cancelled classes, honest "not booked"
reasons, no false "will retry", no duplicate messages, clean-up, and the admin UI lock.

Reuses the Telegram test set-up (fake Telegram + fake studio). Run from pilates_bot/: python -m pytest tests
"""
import importlib
from datetime import date, timedelta

from fastapi.testclient import TestClient

from app.booking import book_class, first_weekly_date
from app.db import BELCO
from app.engine import booking_state, closed_reason
from app.telegram import BTN_MINE, BTN_UPCOMING
from app.timefmt import local_time, nice_date
from tests.test_telegram import FRIEND, env, join, open_class, say, tap  # noqa: F401 - env is a fixture

OPEN, LATER = 0, 1   # indexes into world["sessions"]


def friend(env):
    return env["db"].member_by_telegram(FRIEND)


def weekly_rule(env, idx=OPEN, member=None):
    s = env["world"]["sessions"][idx]
    d = date.fromisoformat(s["sessionDate"])
    m = member or friend(env)
    rid = env["db"].save_rule(None, [m["id"]], label="test", site_id=BELCO, weekday=d.weekday(),
                              start_time=s["startTime"][:5], session_name=s["sessionName"], instructor="",
                              session_id=s["sessionID"], enabled=1, on_date="")
    return rid, d


def sent_since(env, n):
    return env["tg"].sent(FRIEND)[n:]


# ------------------------------------------------------------ studio states
def test_booking_state_reads_the_studio_words():
    assert booking_state({"bookingStatus": ""}) == ""
    assert booking_state({"bookingStatus": "booked"}) == "booked"
    assert booking_state({"bookingStatus": "ineligible"}) == "ineligible"
    assert booking_state({"bookingStatus": "Late Cancel"}) == "cancelled"
    assert booking_state({"bookingStatus": "Waitlisted"}) == "waitlisted"
    assert booking_state({"bookingStatus": "something new"}) == "unknown"
    assert closed_reason({"sessionStatus": "open"}) == ""
    assert "full" in closed_reason({"sessionStatus": "waitlist"})
    assert "closed" in closed_reason({"sessionStatus": "closed"})


def test_ineligible_class_is_not_shown_as_booked_and_not_recorded_as_booked(env):
    env["world"]["sessions"][OPEN]["bookingStatus"] = "ineligible"
    join(env)
    open_class(env, FRIEND, "Reformer Pilates")
    text = env["tg"].last_text(FRIEND)
    assert "already booked" not in text and "can't book this class" in text
    tap(env, FRIEND, env["tg"].button(FRIEND, "Just this once"))
    assert env["world"]["checkouts"] == []
    assert not env["db"].rules_for_member(friend(env)["id"])         # nothing saved for a class they can't book
    # The nightly run gives up on it (it used to record it as "Already booked").
    _, d = weekly_rule(env)
    _, outcomes = env["engine"].run([d], "scheduled")
    assert [o.status for o in outcomes] == ["gave_up"] and env["world"]["checkouts"] == []


def test_ineligible_shows_in_the_class_list(env):
    env["world"]["sessions"][OPEN]["bookingStatus"] = "ineligible"
    join(env)
    open_class(env, FRIEND, "Reformer Pilates")
    tap(env, FRIEND, env["tg"].button(FRIEND, "Back"))
    labels = [b["text"] for b in env["tg"].buttons(FRIEND)]
    assert any("Reformer Pilates" in t and "not on your pack" in t and not t.startswith("✅") for t in labels)


def test_full_class_says_full_and_one_off_is_not_saved(env):
    env["world"]["sessions"][OPEN]["sessionStatus"] = "waitlist"
    join(env)
    open_class(env, FRIEND, "Reformer Pilates")
    text = env["tg"].last_text(FRIEND)
    assert "full" in text and "Booking is open" not in text
    tap(env, FRIEND, env["tg"].button(FRIEND, "Just this once"))
    assert "full" in env["tg"].last_text(FRIEND) and env["world"]["checkouts"] == []
    assert not env["db"].rules_for_member(friend(env)["id"])


def test_full_class_every_week_is_honest_about_this_week(env):
    env["world"]["sessions"][OPEN]["sessionStatus"] = "waitlist"
    join(env)
    open_class(env, FRIEND, "Reformer Pilates")
    tap(env, FRIEND, env["tg"].button(FRIEND, "Every week"))
    text = env["tg"].last_text(FRIEND)
    assert "Couldn't book" in text and "will retry" not in text and "every week" in text.lower()
    assert len(env["db"].rules_for_member(friend(env)["id"])) == 1


def test_cancelled_on_the_studio_site_is_left_alone(env):
    join(env)
    env["world"]["sessions"][OPEN]["bookingStatus"] = "cancelled"
    _, d = weekly_rule(env)
    _, outcomes = env["engine"].run([d], "scheduled")
    assert [o.status for o in outcomes] == ["skipped"] and env["world"]["checkouts"] == []


def test_waitlisted_is_its_own_state(env):
    join(env)
    env["world"]["sessions"][OPEN]["bookingStatus"] = "waitlisted"
    _, d = weekly_rule(env)
    _, outcomes = env["engine"].run([d], "scheduled")
    assert [o.status for o in outcomes] == ["waitlisted"] and env["world"]["checkouts"] == []


# ------------------------------------------------------ honest "not booked"
def test_login_failure_is_explained_then_cleared_by_a_new_password(env):
    join(env)
    db, engine = env["db"], env["engine"]
    m = friend(env)
    _, d = weekly_rule(env)
    db.set_member_password(m["id"], env["bot"].vault.encrypt("bad"))   # their studio password changed
    engine.forget_login(m["id"])
    n = len(env["tg"].sent(FRIEND))
    engine.run([d], "scheduled")
    note = " ".join(p["text"] for p in sent_since(env, n))
    assert "Login failed" in note and "Change my studio password" in note
    say(env, FRIEND, BTN_UPCOMING)
    assert "didn't accept your password" in env["tg"].last_text(FRIEND)
    tap(env, FRIEND, "pw")
    say(env, FRIEND, "pw")
    say(env, FRIEND, BTN_UPCOMING)
    assert "didn't accept your password" not in env["tg"].last_text(FRIEND)


def test_class_not_found_reason_is_recorded(env):
    join(env)
    m = friend(env)
    d = env["today"] + timedelta(days=2)
    env["db"].save_rule(None, [m["id"]], label="Moved class", site_id=BELCO, weekday=d.weekday(), start_time="09:30",
                        session_name="Reformer", instructor="", session_id="GONE", enabled=1, on_date="")
    _, outcomes = env["engine"].run([d], "scheduled")
    assert [o.status for o in outcomes] == ["not_found"] and "9:30am" in outcomes[0].message
    say(env, FRIEND, BTN_UPCOMING)
    text = env["tg"].last_text(FRIEND)
    assert "no 9:30am class" in text
    r = env["admin"].get("/upcoming")
    assert "Not booked: Class not found" in r.text and "9:30am" in r.text


def test_failed_attempt_after_booking_night_says_not_booked_not_will_retry(env):
    join(env)
    m = friend(env)
    rid, d = weekly_rule(env)
    s = dict(env["world"]["sessions"][OPEN], _start="18:00", _site_id=BELCO)
    env["db"].save_attempt(member_id=m["id"], rule_id=rid, session=s, session_date=d.isoformat(),
                           status="not_open", message="Class is full (waitlist only)")
    say(env, FRIEND, BTN_UPCOMING)
    text = env["tg"].last_text(FRIEND)
    assert "Not booked" in text and "Class is full" in text and "will retry" not in text


def test_admin_upcoming_has_no_skip_on_rows_that_cannot_be_skipped(env):
    join(env)
    m = friend(env)
    d = env["today"] + timedelta(days=2)
    env["db"].save_rule(None, [m["id"]], label="Moved class", site_id=BELCO, weekday=d.weekday(), start_time="09:30",
                        session_name="Reformer", instructor="", session_id="GONE", enabled=1, on_date="")
    r = env["admin"].get("/upcoming")
    row = r.text.split("Moved class", 1)[1].split("</tr>", 1)[0]
    assert "Not booked" in row and ">Skip<" not in row


# ------------------------------------------------------------- messages
def test_friends_only_get_the_final_word_at_midnight(env):
    join(env)
    _, d = weekly_rule(env)
    env["world"]["sessions"][OPEN]["sessionStatus"] = "closed"     # not open yet at 00:00:00
    n = len(env["tg"].sent(FRIEND))
    env["engine"].run([d], "scheduled")
    assert sent_since(env, n) == []                                 # no "not open - will retry" noise
    env["world"]["sessions"][OPEN]["sessionStatus"] = "open"
    env["engine"].run([d], "retry")
    assert any("Booked" in p["text"] for p in sent_since(env, n))


def test_notification_dates_are_readable(env):
    join(env)
    _, d = weekly_rule(env)
    n = len(env["tg"].sent(FRIEND))
    env["engine"].run([d], "scheduled")
    text = sent_since(env, n)[-1]["text"]
    assert f"{d:%a %d %b}" in text and d.isoformat() not in text and "6:00pm" in text


def test_weekly_booking_names_the_real_first_date(env):
    join(env)
    engine = env["engine"]
    far = env["today"] + timedelta(days=17)      # picked a class weeks away...
    reply = book_class(env["db"], engine, engine.settings, member_ids=[friend(env)["id"]], site_id=BELCO,
                       session_id="X", d=far, name="Yin Yoga", start="19:20", weekly=True, notify=False)
    first = first_weekly_date(engine, far.weekday())   # ...but the bot books the first unopened week
    assert first < far and f"{first:%a %d %b}" in reply.message
    assert engine.opening_date() < first <= engine.opening_date() + timedelta(days=7)


def test_stopping_the_last_person_removes_the_booking(env):
    join(env)
    open_class(env, FRIEND, "Yin Yoga")
    tap(env, FRIEND, env["tg"].button(FRIEND, "Every week"))
    assert len(env["db"].rules()) == 8                      # 7 seeded + this one
    say(env, FRIEND, BTN_MINE)
    tap(env, FRIEND, env["tg"].button(FRIEND, "Stop"))
    tap(env, FRIEND, env["tg"].button(FRIEND, "Yes, stop it"))
    assert len(env["db"].rules()) == 7                      # no empty row left behind
    # Seeded rules with nobody on them are untouched.
    assert all(r["label"] != "test" for r in env["db"].rules())


def test_prune_drops_old_logs_and_past_one_offs_but_keeps_history(env):
    db = env["db"]
    join(env)
    m = friend(env)
    old = (env["today"] - timedelta(days=60)).isoformat()
    rid = db.save_rule(None, [m["id"]], label="old", site_id=BELCO, weekday=0, start_time="09:00",
                       session_name="Old", instructor="", session_id="", enabled=1, on_date=old)
    db.save_attempt(member_id=m["id"], rule_id=rid, session={"sessionID": "Z", "sessionName": "Old"},
                    session_date=old, status="booked")
    run_id = db.start_run("scheduled")
    db.x("UPDATE runs SET started_at='2020-01-01T00:00:00+00:00' WHERE id=?", (run_id,))
    db.prune(env["today"].isoformat())
    assert db.rule(rid) is None and db.run(run_id) is None
    assert any(a["session_name"] == "Old" for a in db.attempts())   # history kept


def test_time_helpers():
    from zoneinfo import ZoneInfo
    assert nice_date("2026-12-07") == "Mon 07 Dec" and nice_date("junk") == "junk"
    assert local_time("2026-11-29T05:29:48+00:00", ZoneInfo("Australia/Sydney")) == "Sun 29 Nov 4:29pm"


# ------------------------------------------------------------- admin lock
def test_admin_ui_only_answers_home_assistant_when_running_as_an_app(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SUPERVISOR_TOKEN", "x")
    monkeypatch.delenv("WEB_PASSWORD", raising=False)
    from app import config, main
    importlib.reload(config)
    importlib.reload(main)
    app, *_ = main.build()
    # Another app on HA's network (or a forged ingress header) is refused...
    assert TestClient(app).get("/").status_code == 403
    assert TestClient(app, headers={"X-Ingress-Path": "/x"}).get("/").status_code == 403
    # ...HA's ingress proxy gets in.
    async def from_ingress(scope, receive, send):
        if scope["type"] == "http":
            scope = dict(scope, client=("172.30.32.2", 5000))
        await app(scope, receive, send)

    assert TestClient(from_ingress, headers={"X-Ingress-Path": "/x"}).get("/").status_code == 200


def test_every_week_on_a_class_their_pack_does_not_cover_is_refused(env):
    env["world"]["sessions"][OPEN]["bookingStatus"] = "ineligible"
    join(env)
    open_class(env, FRIEND, "Reformer Pilates")
    tap(env, FRIEND, env["tg"].button(FRIEND, "Every week"))
    assert "can't book" in env["tg"].last_text(FRIEND)
    assert not env["db"].rules_for_member(friend(env)["id"])


def test_new_studios_are_added_once(tmp_path):
    from app.db import DB
    path = str(tmp_path / "x.db")
    db = DB(path)
    names = {s["name"] for s in db.sites()}
    assert names == {"Yarralumla", "Belconnen", "Gungahlin", "Dickson", "Braddon"}
    db.delete_site("TUxseFdsSUZUWFk3WVdoUUd1UWxoZz09")          # admin removes Dickson...
    db.conn.close()
    assert "Dickson" not in {s["name"] for s in DB(path).sites()}  # ...and it stays removed after a restart


def test_telegram_lists_every_studio(env):
    join(env)
    say(env, FRIEND, "➕ Add a class")
    labels = [b["text"] for b in env["tg"].buttons(FRIEND)]
    assert [l.replace("📍 ", "") for l in labels] == ["Belconnen", "Braddon", "Dickson", "Gungahlin", "Yarralumla"]


def test_discord_username_does_not_break_the_report(monkeypatch, tmp_path):
    """A username in the Discord field made Discord reject every nightly report (HTTP 400 allowed_mentions)."""
    from app.config import Settings
    from app.db import DB
    from app.engine import Outcome
    from app.notify import Notifier, discord_id
    assert discord_id("123456789012345678") == "123456789012345678"
    assert discord_id("<@123456789012345678>") == "123456789012345678"
    assert discord_id("emaly1234") == "" and discord_id("") == ""
    db = DB(str(tmp_path / "n.db"))
    mid = db.save_member(None, name="Emaly", email="e@x", password_enc="x", package_subscription_id="",
                         discord_user_id="emaly1234", ha_notify_service="", enabled=1)
    n = Notifier(Settings(discord_webhook_url="https://discord.invalid/hook"), db)
    sent = []
    monkeypatch.setattr(n, "_discord", lambda payload: sent.append(payload) or True)
    n._discord_report([Outcome(mid, "Emaly", "booked", session_name="Reformer", session_date="2026-12-07")])
    assert sent and sent[0]["allowed_mentions"] == {"users": []} and "<@" not in sent[0]["content"]


def test_midnight_results_are_silent_but_daytime_ones_are_not(env):
    join(env)
    _, d = weekly_rule(env)
    n = len(env["tg"].sent(FRIEND))
    env["engine"].run([d], "scheduled")
    night = sent_since(env, n)
    assert night and all(p.get("disable_notification") is True for p in night)
    env["db"].x("DELETE FROM attempts")
    n = len(env["tg"].sent(FRIEND))
    env["engine"].run([d], "manual")          # e.g. you pressed "Book now" for her during the day
    day = sent_since(env, n)
    assert day and not any(p.get("disable_notification") for p in day)
