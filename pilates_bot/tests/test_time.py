"""12-hour display, the 'not booked' label, and daylight saving. Run from pilates_bot/: python -m pytest tests"""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.booking import booking_run_passed
from app.config import Settings
from app.scheduler import Scheduler
from app.timefmt import ampm

SYD = ZoneInfo("Australia/Sydney")


@pytest.mark.parametrize("value,expected", [
    ("18:10", "6:10pm"), ("09:30", "9:30am"), ("9:05", "9:05am"), ("00:00:00", "midnight"),
    ("12:00", "noon"), ("12:30", "12:30pm"), ("00:15", "12:15am"), ("23:59:59", "11:59pm"),
    ("", ""), (None, ""), ("TBA", "TBA"), (time(7, 0), "7:00am"),
    (datetime(2026, 11, 30, 0, 0, tzinfo=SYD), "midnight"),
])
def test_ampm(value, expected):
    assert ampm(value) == expected


class _Engine:
    def __init__(self, settings):
        self.settings = settings
        self.tz = ZoneInfo(settings.timezone)

    def opening_date(self, on):
        return on + timedelta(days=self.settings.days_ahead)


def sched(run_at="00:00:00"):
    return Scheduler(_Engine(Settings(run_at=run_at)), notifier=None)


@pytest.mark.parametrize("before", [
    datetime(2026, 10, 3, 12, 0, tzinfo=SYD),   # day before DST starts (Sun 4 Oct 2026, 2am -> 3am)
    datetime(2027, 4, 3, 12, 0, tzinfo=SYD),    # day before DST ends (Sun 4 Apr 2027, 3am -> 2am)
])
def test_midnight_run_is_still_local_midnight_across_dst(before):
    s = sched()
    first = s.compute_next(before)
    second = s.compute_next(first + timedelta(seconds=1))
    third = s.compute_next(second + timedelta(seconds=1))
    for run in (first, second, third):
        local = datetime.fromtimestamp(run.timestamp(), SYD)
        assert (local.hour, local.minute) == (0, 0)
    # The real gap between runs is 24 hours except across the change night (23 or 25 hours).
    gaps = sorted(round((b.timestamp() - a.timestamp()) / 3600) for a, b in ((first, second), (second, third)))
    assert gaps in ([23, 24], [24, 24], [24, 25])
    # Classes booked are always 7 calendar days ahead, whatever the clocks did.
    for run in (first, second, third):
        assert s.engine.opening_date(run.date()) == run.date() + timedelta(days=7)


def test_retries_after_midnight_are_real_minutes_on_change_night():
    s = sched()
    fire = s.compute_next(datetime(2026, 10, 3, 23, 0, tzinfo=SYD))   # 00:00 on 4 Oct, DST starts at 2am
    for minutes in (0.5, 2, 5, 15, 60):
        assert (fire + timedelta(minutes=minutes)).timestamp() - fire.timestamp() == minutes * 60


def test_catchup_finds_last_nights_run_across_dst():
    s = sched()
    now = datetime(2026, 10, 4, 4, 0, tzinfo=SYD)   # 4am, after the 2am->3am jump; midnight was 3 real hours ago
    missed = s.missed_run(now)
    assert missed is not None and (now.timestamp() - missed.timestamp()) / 3600 == 3


def test_booking_run_passed():
    st = Settings()
    opens = date(2026, 11, 28)
    assert booking_run_passed(st, opens, datetime(2026, 11, 28, 0, 0, 1, tzinfo=SYD))
    assert not booking_run_passed(st, opens, datetime(2026, 11, 27, 23, 59, tzinfo=SYD))
    assert booking_run_passed(st, opens, datetime(2026, 11, 29, 9, 0, tzinfo=SYD))
