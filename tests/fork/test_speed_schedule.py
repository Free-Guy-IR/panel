from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.fork.speed_schedule import (
    ALWAYS,
    WINDOW,
    Schedule,
    ScheduleError,
    ZoneUnavailable,
    active_at,
    days_to_mask,
    describe,
    format_hhmm,
    load_zone,
    mask_to_days,
    next_change,
    parse_hhmm,
    window_schedule,
    zone_error,
)

TEHRAN = ZoneInfo("Asia/Tehran")
BERLIN = ZoneInfo("Europe/Berlin")
ALL_DAYS = ["sat", "sun", "mon", "tue", "wed", "thu", "fri"]
SAT_TO_WED = ["sat", "sun", "mon", "tue", "wed"]


def _tehran(*parts) -> datetime:
    return datetime(*parts, tzinfo=TEHRAN)


DAY = window_schedule("08:00", "18:00", ALL_DAYS)
OVERNIGHT = window_schedule("08:00", "01:00", ALL_DAYS)
WORKWEEK_OVERNIGHT = window_schedule("08:00", "01:00", SAT_TO_WED)


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (_tehran(2026, 12, 2, 7, 59, 59), False),
        (_tehran(2026, 12, 2, 8, 0), True),
        (_tehran(2026, 12, 2, 12, 0), True),
        (_tehran(2026, 12, 2, 17, 59, 59), True),
        (_tehran(2026, 12, 2, 18, 0), False),
        (_tehran(2026, 12, 2, 18, 1), False),
    ],
    ids=["before start", "at start", "inside", "last second", "at end", "after end"],
)
def test_a_same_day_window_has_its_start_inside_and_its_end_outside(moment, expected):
    assert active_at(DAY, moment) is expected


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (_tehran(2026, 12, 2, 7, 59), False),
        (_tehran(2026, 12, 2, 8, 0), True),
        (_tehran(2026, 12, 2, 23, 59), True),
        (_tehran(2026, 12, 3, 0, 0), True),
        (_tehran(2026, 12, 3, 0, 59, 59), True),
        (_tehran(2026, 12, 3, 1, 0), False),
        (_tehran(2026, 12, 3, 4, 0), False),
    ],
    ids=["before start", "at start", "before midnight", "at midnight", "last second", "at end", "between windows"],
)
def test_a_window_crossing_midnight_ends_the_next_day(moment, expected):
    assert active_at(OVERNIGHT, moment) is expected


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (_tehran(2026, 12, 2, 23, 0), True),
        (_tehran(2026, 12, 3, 0, 30), True),
        (_tehran(2026, 12, 3, 1, 0), False),
        (_tehran(2026, 12, 3, 8, 0), False),
        (_tehran(2026, 12, 3, 23, 0), False),
        (_tehran(2026, 12, 4, 0, 30), False),
        (_tehran(2026, 12, 4, 8, 0), False),
        (_tehran(2026, 12, 5, 0, 30), False),
        (_tehran(2026, 12, 5, 8, 0), True),
    ],
    ids=[
        "wednesday evening",
        "thursday 00:30 from wednesday",
        "thursday 01:00",
        "thursday 08:00",
        "thursday evening",
        "friday 00:30",
        "friday 08:00",
        "saturday 00:30",
        "saturday 08:00",
    ],
)
def test_the_day_a_window_starts_on_decides(moment, expected):
    assert moment.strftime("%a") in {"Wed", "Thu", "Fri", "Sat"}
    assert active_at(WORKWEEK_OVERNIGHT, moment) is expected


@pytest.mark.parametrize("day", ["2026-03-21", "2026-06-01", "2026-09-22"])
def test_tehran_windows_follow_the_plus_three_thirty_offset_on_the_old_daylight_saving_dates(day):
    start = datetime.fromisoformat(f"{day}T04:30:00+00:00")
    assert active_at(DAY, start) is True
    assert active_at(DAY, start - timedelta(seconds=1)) is False
    assert active_at(DAY, datetime.fromisoformat(f"{day}T14:30:00+00:00")) is False


def test_a_start_in_a_skipped_hour_moves_forward_by_the_skip():
    rule = window_schedule("02:30", "04:00", ["sun"], "Europe/Berlin")
    assert active_at(rule, datetime(2026, 3, 29, 1, 29, 59, tzinfo=UTC)) is False
    assert active_at(rule, datetime(2026, 3, 29, 1, 30, tzinfo=UTC)) is True
    assert datetime(2026, 3, 29, 1, 30, tzinfo=UTC).astimezone(BERLIN).strftime("%H:%M") == "03:30"
    assert active_at(rule, datetime(2026, 3, 29, 2, 0, tzinfo=UTC)) is False


def test_a_start_in_a_repeated_hour_is_taken_at_its_first_occurrence():
    rule = window_schedule("02:30", "05:00", ["sun"], "Europe/Berlin")
    assert active_at(rule, datetime(2026, 10, 25, 0, 29, 59, tzinfo=UTC)) is False
    assert active_at(rule, datetime(2026, 10, 25, 0, 30, tzinfo=UTC)) is True
    assert next_change(rule, datetime(2026, 10, 25, 0, 0, tzinfo=UTC)) == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)


def test_always_and_paused_rules_ignore_the_clock():
    always = Schedule()
    paused = replace(OVERNIGHT, enabled=False)
    for hour in range(24):
        moment = _tehran(2026, 12, 2, hour, 0)
        assert active_at(always, moment) is True
        assert active_at(paused, moment) is False
    assert next_change(always, _tehran(2026, 12, 2, 12, 0)) is None
    assert next_change(paused, _tehran(2026, 12, 2, 12, 0)) is None
    assert active_at(replace(always, enabled=False), _tehran(2026, 12, 2, 12, 0)) is False


def test_next_change_walks_the_week_and_skips_days_without_a_window():
    wednesday_noon = _tehran(2026, 12, 2, 12, 0)
    assert next_change(WORKWEEK_OVERNIGHT, wednesday_noon) == _tehran(2026, 12, 3, 1, 0)
    assert next_change(WORKWEEK_OVERNIGHT, _tehran(2026, 12, 3, 1, 0)) == _tehran(2026, 12, 5, 8, 0)
    assert next_change(WORKWEEK_OVERNIGHT, _tehran(2026, 12, 3, 0, 59)) == _tehran(2026, 12, 3, 1, 0)
    assert next_change(OVERNIGHT, _tehran(2026, 12, 2, 7, 0)) == _tehran(2026, 12, 2, 8, 0)
    assert next_change(OVERNIGHT, _tehran(2026, 12, 2, 8, 0)) == _tehran(2026, 12, 3, 1, 0)
    only_friday = window_schedule("10:00", "11:00", ["fri"])
    assert next_change(only_friday, _tehran(2026, 12, 4, 11, 0)) == _tehran(2026, 12, 11, 10, 0)


def test_next_change_and_active_agree_on_every_boundary_of_a_week():
    moment = _tehran(2026, 11, 28, 0, 0)
    end = moment + timedelta(days=7)
    state = active_at(WORKWEEK_OVERNIGHT, moment)
    while moment < end:
        boundary = next_change(WORKWEEK_OVERNIGHT, moment)
        assert boundary is not None and boundary > moment
        assert active_at(WORKWEEK_OVERNIGHT, boundary - timedelta(seconds=1)) is state
        state = active_at(WORKWEEK_OVERNIGHT, boundary)
        assert active_at(WORKWEEK_OVERNIGHT, boundary - timedelta(seconds=1)) is not state
        moment = boundary


@pytest.mark.parametrize(
    ("start", "end", "days", "zone"),
    [
        ("08:00", "08:00", ALL_DAYS, "Asia/Tehran"),
        ("24:00", "08:00", ALL_DAYS, "Asia/Tehran"),
        ("7:5", "08:00", ALL_DAYS, "Asia/Tehran"),
        ("08:00", "8:00", ALL_DAYS, "Asia/Tehran"),
        ("08:60", "09:00", ALL_DAYS, "Asia/Tehran"),
        ("08:00", "09:00", [], "Asia/Tehran"),
        ("08:00", "09:00", ["sat", "sat"], "Asia/Tehran"),
        ("08:00", "09:00", ["saturday"], "Asia/Tehran"),
        ("08:00", "09:00", ALL_DAYS, "Mars/Olympus"),
        ("08:00", "09:00", ALL_DAYS, ""),
    ],
    ids=[
        "start equals end",
        "24:00",
        "7:5",
        "single digit hour",
        "minute 60",
        "no day",
        "repeated day",
        "unknown day",
        "unknown zone",
        "empty zone",
    ],
)
def test_bad_windows_are_refused(start, end, days, zone):
    with pytest.raises(ScheduleError):
        window_schedule(start, end, days, zone)


def test_a_rule_whose_zone_stops_loading_reports_an_error_and_never_guesses():
    broken = replace(OVERNIGHT, timezone="Gone/Zone")
    assert zone_error(broken) == "the time zone 'Gone/Zone' cannot be loaded"
    assert zone_error(OVERNIGHT) is None
    assert load_zone("Gone/Zone") is None
    assert next_change(broken, _tehran(2026, 12, 2, 12, 0)) is None
    with pytest.raises(ZoneUnavailable):
        active_at(broken, _tehran(2026, 12, 2, 12, 0))


def test_days_round_trip_with_monday_as_bit_zero_and_saturday_first_in_the_api():
    assert days_to_mask(["mon"]) == 1
    assert days_to_mask(["sun"]) == 64
    assert days_to_mask(ALL_DAYS) == 127
    assert days_to_mask(SAT_TO_WED) == 0b1100111
    assert mask_to_days(127) == ALL_DAYS
    assert mask_to_days(days_to_mask(["wed", "sat"])) == ["sat", "wed"]


def test_times_round_trip_as_hh_mm():
    assert parse_hhmm("00:00") == 0
    assert parse_hhmm("23:59") == 1439
    assert parse_hhmm("08:00") == 480
    assert format_hhmm(60) == "01:00"
    assert format_hhmm(1439) == "23:59"
    assert describe(OVERNIGHT) == {
        "mode": WINDOW,
        "start": "08:00",
        "end": "01:00",
        "days": ALL_DAYS,
        "timezone": "Asia/Tehran",
    }
    assert describe(Schedule()) == {"mode": ALWAYS, "timezone": "Asia/Tehran"}


def test_naive_instants_are_refused():
    with pytest.raises(ScheduleError):
        active_at(DAY, datetime(2026, 12, 2, 12, 0, tzinfo=UTC).replace(tzinfo=None))
