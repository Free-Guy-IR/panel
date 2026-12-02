import asyncio
from datetime import timedelta

import pytest

from app.fork.crud import speed as speed_crud, speed_rules as rules_crud
from app.fork.crud.speed_rules import RefreshSummary
from app.fork.jobs import speed_reconcile
from app.fork.operation import speed_push
from tests.api import IS_SQLITE
from tests.fork.speed_helpers import (
    MBIT,
    RuleWorld,
    SpeedNode,
    bump_counter,
    group_cap_revisions,
    local_instant,
    read_counter,
    read_marker,
    read_rule,
    rule_draft,
    rule_member_ids,
)
from tests.fork.test_speed_reconcile_rounds import _eventually, _hold_inside, _sqlite_write_lock_free

OPENING = local_instant(2026, 12, 2, 8, 0)
SECRET = "S3cr3tPassw0rd"


@pytest.fixture
async def world(fleet):
    holder = RuleWorld(fleet)
    await bump_counter()
    yield holder
    await holder.close()


class NoLock:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class Spy:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def warning(self, message, *args, **kwargs) -> None:
        self.lines.append(message % args if args else message)

    info = warning


class Steps:
    def __init__(self, monkeypatch, refresh=None) -> None:
        self.calls: list[str] = []
        self.refresh = refresh
        monkeypatch.setattr(rules_crud, "refresh", self.refreshed)
        monkeypatch.setattr(speed_push, "run_speed_reconcile", self.reconciled)

    async def refreshed(self, now):
        self.calls.append("refresh")
        if self.refresh is not None:
            return await self.refresh(now)
        return RefreshSummary()

    async def reconciled(self, wait=None):
        self.calls.append("reconcile")


def _leadership(monkeypatch, *, needed: bool, leading: list[bool]) -> None:
    monkeypatch.setattr(speed_reconcile, "_reconcile_tasks", [])
    monkeypatch.setattr(speed_reconcile, "needs_job_leader", lambda: needed)
    monkeypatch.setattr(speed_reconcile, "is_job_leader", lambda: leading[0])


def _quick(monkeypatch) -> None:
    monkeypatch.setattr(speed_reconcile, "ROUND_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(speed_reconcile, "ROUND_WAIT_SECONDS", 0.5)


def _start() -> None:
    speed_reconcile._reconcile_tasks.append(asyncio.create_task(speed_reconcile._reconcile_forever()))


async def test_a_follower_never_refreshes_and_its_first_round_as_leader_refreshes_before_delivering(fleet, monkeypatch):
    steps = Steps(monkeypatch)
    leading = [False]
    _leadership(monkeypatch, needed=True, leading=leading)
    _quick(monkeypatch)
    _start()
    try:
        await asyncio.sleep(0.3)
        following = list(steps.calls)
        leading[0] = True
        served = await _eventually(lambda: len(steps.calls) >= 2, 3.0)
    finally:
        await speed_reconcile.stop_speed_reconcile()

    assert following == []
    assert served
    assert steps.calls[:2] == ["refresh", "reconcile"]


async def test_the_one_worker_path_refreshes_in_every_round_before_delivering(fleet, monkeypatch):
    steps = Steps(monkeypatch)
    _leadership(monkeypatch, needed=False, leading=[False])
    _quick(monkeypatch)
    _start()
    try:
        served = await _eventually(lambda: steps.calls.count("refresh") >= 2, 3.0)
    finally:
        await speed_reconcile.stop_speed_reconcile()

    assert served
    assert steps.calls[:4] == ["refresh", "reconcile", "refresh", "reconcile"]


async def test_a_failing_refresh_is_logged_without_secrets_and_retried_while_delivery_goes_on(fleet, monkeypatch):
    failures = [RuntimeError(f"dial https://speedadmin:{SECRET}@node.example.com:62050 failed")]

    async def flaky(now):
        if failures:
            raise failures.pop()
        return RefreshSummary()

    steps = Steps(monkeypatch, flaky)
    spy = Spy()
    monkeypatch.setattr(speed_push, "logger", spy)
    _leadership(monkeypatch, needed=False, leading=[False])
    _quick(monkeypatch)
    _start()
    try:
        served = await _eventually(lambda: steps.calls.count("refresh") >= 2, 3.0)
    finally:
        await speed_reconcile.stop_speed_reconcile()

    assert served
    assert steps.calls[:3] == ["refresh", "reconcile", "refresh"]
    failed = [line for line in spy.lines if "speed rules" in line]
    assert len(failed) == 1
    assert "RuntimeError" in failed[0]
    assert SECRET not in failed[0]


async def test_two_leaders_refreshing_at_once_make_one_step_and_one_fan_out(world, monkeypatch):
    group = await world.group()
    members = await world.users(3, group)
    level = await world.level(20)
    rule_id = await world.rule(rule_draft(level.id, [group], window=("08:00", "01:00")), OPENING - timedelta(minutes=1))
    monkeypatch.setattr(speed_push._state.here(), "database", NoLock())
    before = await read_counter()

    first, second = await asyncio.gather(rules_crud.refresh(OPENING), rules_crud.refresh(OPENING))

    revision = await read_counter()
    assert revision == before + 1
    assert sorted([first.revision, second.revision], key=lambda value: value is not None) == [None, revision]
    assert [first.fanned_out, second.fanned_out].count(True) == 1
    assert await read_marker() == revision
    assert (await read_rule(rule_id)).active is True
    assert await group_cap_revisions(members) == {user_id: revision for user_id in members}


async def test_stopping_the_loop_lets_a_refresh_transaction_finish_before_it_cancels(world, monkeypatch):
    group = await world.group()
    level = await world.level(20)
    rule_id = await world.rule(rule_draft(level.id, [group]), OPENING)
    joined = await world.users(2, group)
    entered = asyncio.Event()
    steps: list[str] = []
    real = speed_crud.next_commit_revision

    async def slow(db):
        revision = await real(db)
        entered.set()
        try:
            await _hold_inside(db, 0.6)
        except BaseException as exc:
            steps.append(type(exc).__name__)
            raise
        steps.append("finished")
        return revision

    monkeypatch.setattr(speed_crud, "next_commit_revision", slow)
    _leadership(monkeypatch, needed=False, leading=[False])
    _start()
    try:
        await asyncio.wait_for(entered.wait(), 5)
    finally:
        await speed_reconcile.stop_speed_reconcile()

    assert steps == ["finished"]
    assert await rule_member_ids(rule_id) == set(joined)
    assert not IS_SQLITE or _sqlite_write_lock_free()


@pytest.mark.parametrize(
    ("ahead", "wait"),
    [(None, 10.0), (3.0, 3.0), (9.5, 9.5), (25.0, 10.0), (0.2, 0.5), (0.0, 0.5), (-40.0, 0.5)],
)
def test_the_wait_is_the_time_to_the_next_boundary_between_half_a_second_and_ten(ahead, wait):
    boundary = None if ahead is None else OPENING + timedelta(seconds=ahead)

    assert speed_reconcile._round_wait(boundary, OPENING) == pytest.approx(wait)


async def test_a_boundary_three_seconds_ahead_is_applied_within_a_second_after_it(world, monkeypatch):
    group = await world.group()
    members = await world.users(2, group)
    (node_id,) = await world.nodes(1)
    node = SpeedNode()
    world.fleet.install({node_id: node})
    level = await world.level(20)
    await world.rule(rule_draft(level.id, [group], window=("08:00", "01:00")), OPENING - timedelta(minutes=5))
    world.fleet.clock = OPENING - timedelta(seconds=3)
    real = rules_crud.refresh
    applied_at = []
    waits = []

    async def watched(now):
        summary = await real(now)
        if summary.toggled_rule_ids:
            applied_at.append(now)
        return summary

    async def fake_sleep(wake, seconds):
        waits.append(seconds)
        if applied_at and len(waits) >= 3:
            await asyncio.Event().wait()
        world.fleet.advance(seconds)
        await asyncio.sleep(0)

    monkeypatch.setattr(rules_crud, "refresh", watched)
    monkeypatch.setattr(speed_reconcile, "_sleep_until_woken", fake_sleep)
    _leadership(monkeypatch, needed=False, leading=[False])
    _start()
    try:
        parked = await _eventually(lambda: len(waits) >= 3, 10.0)
    finally:
        await speed_reconcile.stop_speed_reconcile()

    assert parked
    assert waits[0] == pytest.approx(3.0)
    assert len(applied_at) == 1
    assert OPENING <= applied_at[0] <= OPENING + timedelta(seconds=1)
    enforced = node.model.enforced()
    assert {user_id: enforced.get(str(user_id)) for user_id in members} == {
        user_id: (20 * MBIT, 0) for user_id in members
    }
