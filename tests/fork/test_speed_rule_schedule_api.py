import asyncio
from datetime import UTC, datetime

import pytest
from fastapi import status
from sqlalchemy import update

from app.fork.models.speed_rules import SpeedRule
from app.fork.operation import speed_push
from tests.api import TestSession
from tests.fork.speed_helpers import commit_revision
from tests.fork.speed_rule_helpers import (
    EVERY_DAY,
    RuleWorld,
    get_rule,
    group_caps,
    list_rules,
    post_rule,
    rule_body,
    stored_rule,
)

WEDNESDAY_NOON = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
NAMAH_WINDOW = {"mode": "window", "start": "08:00", "end": "01:00", "timezone": "Asia/Tehran"}


@pytest.fixture(autouse=True)
def no_push(monkeypatch):
    monkeypatch.setattr(speed_push, "schedule_push", lambda entries: None)


@pytest.fixture
def clock(monkeypatch):
    now = [WEDNESDAY_NOON]
    monkeypatch.setattr("app.fork.routers.speed_rules.panel_clock", lambda: now[0])
    return now


@pytest.fixture
def world(access_token):
    holder = RuleWorld(access_token)
    try:
        yield holder
    finally:
        holder.close()


async def _rezone(rule_id: int, zone: str) -> None:
    async with TestSession() as db:
        await db.execute(update(SpeedRule).where(SpeedRule.id == rule_id).values(timezone=zone))
        await db.commit()


def test_a_rule_created_inside_its_window_is_active_at_once_and_says_when_it_ends(access_token, world, clock):
    level = world.level(down_mbps=20)
    group = world.group()
    member = world.user(group)

    rule = world.rule(level["id"], [group], schedule=NAMAH_WINDOW)
    panel = list_rules(access_token).json()

    assert rule["schedule"] == {**NAMAH_WINDOW, "days": EVERY_DAY}
    assert (rule["active_now"], rule["active_applied"]) == (True, True)
    assert rule["next_change_at"] == "2026-12-02T21:30:00Z"
    assert rule["next_change_local"] == "2026-12-03T01:00:00+03:30"
    assert rule["zone_error"] is None
    assert panel["panel_time"] == "2026-12-02T12:00:00Z"
    stored = stored_rule(rule["id"])
    assert (stored.schedule_mode, stored.window_start_minute, stored.window_end_minute, stored.days_mask) == (
        "window",
        480,
        60,
        127,
    )
    assert (stored.active, stored.timezone) == (True, "Asia/Tehran")
    assert group_caps([member["id"]]) == {member["id"]: rule["state_revision"]}


def test_a_rule_created_outside_its_window_waits_for_its_start_and_lists_days_from_saturday(world, clock):
    level = world.level()
    group = world.group()

    rule = world.rule(
        level["id"],
        [group],
        schedule={"mode": "window", "start": "18:00", "end": "20:00", "days": ["fri", "wed"]},
    )

    assert rule["schedule"] == {
        "mode": "window",
        "start": "18:00",
        "end": "20:00",
        "days": ["wed", "fri"],
        "timezone": "Asia/Tehran",
    }
    assert (rule["active_now"], rule["active_applied"]) == (False, False)
    assert rule["next_change_at"] == "2026-12-02T14:30:00Z"
    assert rule["next_change_local"] == "2026-12-02T18:00:00+03:30"
    assert stored_rule(rule["id"]).active is False


def test_the_day_a_window_starts_on_decides_and_the_answer_follows_the_panel_clock(access_token, world, clock):
    level = world.level()
    group = world.group()
    clock[0] = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)
    rule = world.rule(
        level["id"],
        [group],
        schedule={"mode": "window", "start": "23:00", "end": "02:00", "days": ["tue"], "timezone": "UTC"},
    )

    clock[0] = datetime(2026, 12, 2, 1, 0, tzinfo=UTC)
    inside = get_rule(access_token, rule["id"]).json()
    clock[0] = datetime(2026, 12, 2, 23, 30, tzinfo=UTC)
    wednesday = get_rule(access_token, rule["id"]).json()

    assert (rule["active_now"], rule["next_change_at"]) == (False, "2026-12-01T23:00:00Z")
    assert (inside["active_now"], inside["active_applied"]) == (True, False)
    assert inside["next_change_at"] == "2026-12-02T02:00:00Z"
    assert inside["next_change_local"] == "2026-12-02T02:00:00Z"
    assert wednesday["active_now"] is False
    assert wednesday["next_change_at"] == "2026-12-08T23:00:00Z"


def test_a_rule_that_always_applies_keeps_the_time_zone_it_was_given(world, clock):
    level = world.level()
    group = world.group()

    given = world.rule(level["id"], [group], schedule={"mode": "always", "timezone": "Europe/Berlin"})
    default = world.rule(level["id"], [group], schedule={"mode": "always"})

    assert given["schedule"] == {
        "mode": "always",
        "start": None,
        "end": None,
        "days": None,
        "timezone": "Europe/Berlin",
    }
    assert default["schedule"]["timezone"] == "Asia/Tehran"
    assert stored_rule(given["id"]).timezone == "Europe/Berlin"
    assert (given["active_now"], given["next_change_at"], given["next_change_local"]) == (True, None, None)


def test_a_paused_window_rule_has_no_next_change(world, clock):
    level = world.level()
    group = world.group()

    rule = world.rule(level["id"], [group], schedule=NAMAH_WINDOW, enabled=False)

    assert (rule["active_now"], rule["active_applied"]) == (False, False)
    assert (rule["next_change_at"], rule["next_change_local"]) == (None, None)


def test_a_rule_whose_zone_no_longer_loads_says_so_and_keeps_its_stored_flag(access_token, world, clock):
    level = world.level()
    group = world.group()
    rule = world.rule(level["id"], [group], schedule=NAMAH_WINDOW)
    asyncio.run(_rezone(rule["id"], "Mars/Olympus_Mons"))

    broken = get_rule(access_token, rule["id"]).json()

    assert broken["zone_error"]
    assert broken["active_now"] is None
    assert broken["active_applied"] is True
    assert (broken["next_change_at"], broken["next_change_local"]) == (None, None)
    assert "zone_error" in {warning["kind"] for warning in broken["warnings"]}
    assert broken["schedule"]["timezone"] == "Mars/Olympus_Mons"


@pytest.mark.parametrize(
    "schedule",
    [
        {"mode": "window"},
        {"mode": "window", "start": "08:00"},
        {"mode": "window", "end": "01:00"},
        {"mode": "window", "start": "8:00", "end": "09:00"},
        {"mode": "window", "start": "24:00", "end": "01:00"},
        {"mode": "window", "start": "12:60", "end": "13:00"},
        {"mode": "window", "start": "08:00:00", "end": "09:00"},
        {"mode": "window", "start": 800, "end": "09:00"},
        {"mode": "window", "start": "08:00", "end": "08:00"},
        {"mode": "window", "start": "08:00", "end": "09:00", "days": []},
        {"mode": "window", "start": "08:00", "end": "09:00", "days": ["sat", "sat"]},
        {"mode": "window", "start": "08:00", "end": "09:00", "days": ["someday"]},
        {"mode": "window", "start": "08:00", "end": "09:00", "timezone": "Mars/Olympus_Mons"},
        {"mode": "window", "start": "08:00", "end": "09:00", "timezone": ""},
        {"mode": "always", "start": "08:00"},
        {"mode": "always", "end": "09:00"},
        {"mode": "always", "days": ["sat"]},
        {"mode": "always", "timezone": "Nowhere/Never"},
        {"mode": "sometimes"},
        {"mode": "window", "start": "08:00", "end": "09:00", "every": "day"},
    ],
    ids=[
        "window without times",
        "window without end",
        "window without start",
        "single digit hour",
        "hour 24",
        "minute 60",
        "seconds",
        "number",
        "start equals end",
        "no days",
        "repeated day",
        "unknown day",
        "zone that does not load",
        "empty zone",
        "always with a start",
        "always with an end",
        "always with days",
        "always with a zone that does not load",
        "unknown mode",
        "unknown key",
    ],
)
def test_invalid_schedules_are_refused_before_anything_is_written(access_token, world, schedule):
    level = world.level()
    group = world.group()
    before = commit_revision()

    response = post_rule(access_token, rule_body(level["id"], [group], schedule=schedule))

    world.keep(response)
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, response.text
    assert commit_revision() == before


def test_a_missing_or_null_schedule_means_the_rule_always_applies(access_token, world, clock):
    level = world.level()
    group = world.group()

    omitted = world.rule(level["id"], [group])
    nulled = post_rule(access_token, {**rule_body(level["id"], [group]), "schedule": None})

    world.keep(nulled)
    assert nulled.status_code == status.HTTP_201_CREATED, nulled.text
    for rule in (omitted, nulled.json()):
        assert rule["schedule"] == {
            "mode": "always",
            "start": None,
            "end": None,
            "days": None,
            "timezone": "Asia/Tehran",
        }
        assert (rule["active_now"], rule["active_applied"], rule["next_change_at"]) == (True, True, None)
