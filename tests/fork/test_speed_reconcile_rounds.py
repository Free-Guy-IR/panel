import asyncio
import logging
import socket
import sqlite3
import time
from unittest.mock import patch

import pytest
from PasarGuardNodeBridge import Health, NodeAPIError
from PasarGuardNodeBridge.grpclib import Node as GrpcNode
from PasarGuardNodeBridge.storage import InMemoryUserSyncStore
from sqlalchemy import text

from app.fork.crud import speed as speed_crud
from app.fork.jobs import speed_reconcile
from app.fork.operation import speed_push
from tests.api import DATABASE_URL, IS_SQLITE
from tests.fork.speed_helpers import SpeedNode
from tests.fork.test_speed_delivery import _assign, _level, _nodes, _states, _users


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _bridge_node(port: int) -> GrpcNode:
    with patch("ssl.SSLContext.load_verify_locations"):
        return GrpcNode(
            address="127.0.0.1",
            port=port,
            api_port=port,
            server_ca="test",
            api_key="00000000-0000-0000-0000-000000000000",
            node_id=f"rounds-{port}",
            user_sync_store=InMemoryUserSyncStore(),
            default_timeout=5,
            logger=logging.getLogger("speed-rounds-test"),
        )


async def _eventually(predicate, timeout: float) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(0.02)
    return True


def _fast_rounds(monkeypatch) -> None:
    monkeypatch.setattr(speed_reconcile, "_reconcile_tasks", [])
    monkeypatch.setattr(speed_reconcile, "ROUND_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(speed_reconcile, "ROUND_TIMEOUT_SECONDS", 1.0, raising=False)
    monkeypatch.setattr(speed_reconcile, "ROUND_WAIT_SECONDS", 0.5, raising=False)


def _start_rounds() -> None:
    speed_reconcile._reconcile_tasks.append(asyncio.create_task(speed_reconcile._reconcile_forever()))


def _own_the_reconcile(monkeypatch, leader_needed: bool) -> None:
    monkeypatch.setattr(speed_reconcile, "needs_job_leader", lambda: leader_needed)
    monkeypatch.setattr(speed_reconcile, "is_job_leader", lambda: leader_needed)


def _newest_revision(request) -> int:
    return max(revision for *_, revision in request[0])


@pytest.mark.parametrize("leader_needed", [False, True], ids=["one-worker", "job-leader"])
@pytest.mark.parametrize("stuck_in", ["snapshot", "pending"])
async def test_a_node_stuck_behind_its_bridge_lock_does_not_hold_back_the_others(
    fleet, monkeypatch, stuck_in, leader_needed
):
    (user_id,) = await _users(fleet, 1)
    stuck_id, other_id = await _nodes(fleet, 2)
    stuck = _bridge_node(_closed_port())
    await stuck.set_health(Health.HEALTHY)
    other = SpeedNode()
    fleet.install({stuck_id: stuck, other_id: other})
    if stuck_in == "pending":
        fleet.reconciled(stuck_id)
        fleet.reconciled(other_id)
    await _assign(user_id, await _level(fleet, 10))
    _fast_rounds(monkeypatch)
    _own_the_reconcile(monkeypatch, leader_needed)
    await stuck._node_lock.acquire()
    _start_rounds()
    try:
        served = await _eventually(lambda: other.requests, 3.0)
        await _assign(user_id, await _level(fleet, 20))
        served_again = await _eventually(lambda: len(other.requests) > 1, 3.0)
        stuck_still_in_its_round = speed_push._state.lock(stuck_id).locked()
    finally:
        await speed_reconcile.stop_speed_reconcile()
        stuck._node_lock.release()
        stuck._close_chan()
        await stuck._json_client.close()

    assert served
    assert served_again
    assert stuck_still_in_its_round
    assert other.requests[0][1] is (stuck_in == "snapshot")
    assert _newest_revision(other.requests[1]) > _newest_revision(other.requests[0])


async def test_a_bridge_lock_held_past_the_send_deadline_fails_the_send_instead_of_the_round(fleet, monkeypatch):
    (user_id,) = await _users(fleet, 1)
    (node_id,) = await _nodes(fleet, 1)
    stuck = _bridge_node(_closed_port())
    await stuck.set_health(Health.HEALTHY)
    fleet.install({node_id: stuck})
    await _assign(user_id, await _level(fleet, 10))
    monkeypatch.setattr(speed_push, "SET_USER_SPEEDS_DEADLINE_SECONDS", 0.3, raising=False)
    await stuck._node_lock.acquire()
    try:
        async with asyncio.timeout(5):
            await speed_push.run_speed_reconcile()
    finally:
        await speed_push.cancel_reconciles()
        stuck._node_lock.release()
        stuck._close_chan()
        await stuck._json_client.close()

    landed = (await _states([node_id], [user_id]))[(node_id, user_id)]
    assert (landed.state, landed.reason) == ("not_applied", speed_push.NODE_UNREACHABLE)


class NodeWithAHungHealthCheck(SpeedNode):
    async def get_health(self):
        await asyncio.Event().wait()


async def test_a_hung_health_check_ends_at_its_timeout_and_sends_nothing(fleet, monkeypatch):
    (user_id,) = await _users(fleet, 1)
    (node_id,) = await _nodes(fleet, 1)
    node = NodeWithAHungHealthCheck()
    fleet.install({node_id: node})
    await _assign(user_id, await _level(fleet, 10))
    monkeypatch.setattr(speed_push, "HEALTH_TIMEOUT_SECONDS", 0.2, raising=False)
    try:
        async with asyncio.timeout(5):
            await speed_push.run_speed_reconcile()
    finally:
        await speed_push.cancel_reconciles()

    assert node.requests == []


def _sqlite_write_lock_free() -> bool:
    probe = sqlite3.connect(DATABASE_URL.split("///", 1)[-1], timeout=0.05)
    try:
        probe.execute("BEGIN IMMEDIATE")
        probe.execute("ROLLBACK")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        probe.close()


async def _hold_inside(db, seconds: float) -> None:
    dialect = db.bind.dialect.name
    if dialect == "sqlite":
        raw = await (await db.connection()).get_raw_connection()
        await raw.driver_connection.create_function("fork_test_hold", 1, time.sleep)
        await db.execute(text("SELECT fork_test_hold(:seconds)"), {"seconds": seconds})
    elif dialect == "postgresql":
        await db.execute(text("SELECT pg_sleep(:seconds)"), {"seconds": seconds})
    else:
        await db.execute(text("SELECT SLEEP(:seconds)"), {"seconds": seconds})


def _slow_recording(monkeypatch, seconds: float, entered: asyncio.Event | None = None) -> list[str]:
    real = speed_crud.record_outcomes
    steps = []

    async def slow(db, *args, **kwargs):
        await real(db, *args, **kwargs)
        await db.flush()
        if entered is not None:
            entered.set()
        try:
            await _hold_inside(db, seconds)
        except BaseException as exc:
            steps.append(type(exc).__name__)
            raise
        steps.append("finished")

    monkeypatch.setattr(speed_crud, "record_outcomes", slow)
    return steps


def _every_deadline_short(monkeypatch, seconds: float) -> None:
    for name in ("SET_USER_SPEEDS_DEADLINE_SECONDS", "NODE_RECONCILE_TIMEOUT_SECONDS", "HEALTH_TIMEOUT_SECONDS"):
        monkeypatch.setattr(speed_push, name, seconds, raising=False)


async def test_a_short_deadline_never_cuts_a_slow_recording_transaction(fleet, monkeypatch):
    (user_id,) = await _users(fleet, 1)
    (node_id,) = await _nodes(fleet, 1)
    fleet.install({node_id: SpeedNode()})
    await _assign(user_id, await _level(fleet, 10))
    _every_deadline_short(monkeypatch, 0.2)
    steps = _slow_recording(monkeypatch, 0.6)

    await speed_push.run_speed_reconcile()

    assert steps == ["finished"]
    assert (await _states([node_id], [user_id]))[(node_id, user_id)].state == "applied"
    assert not IS_SQLITE or _sqlite_write_lock_free()


async def test_stopping_the_reconcile_lets_a_recording_transaction_finish_before_it_cancels(fleet, monkeypatch):
    (user_id,) = await _users(fleet, 1)
    (node_id,) = await _nodes(fleet, 1)
    fleet.install({node_id: SpeedNode()})
    await _assign(user_id, await _level(fleet, 10))
    entered = asyncio.Event()
    steps = _slow_recording(monkeypatch, 0.6, entered)

    await speed_push.run_speed_reconcile(wait=0)
    await asyncio.wait_for(entered.wait(), 5)
    await speed_push.cancel_reconciles()

    assert steps == ["finished"]
    assert (await _states([node_id], [user_id]))[(node_id, user_id)].state == "applied"
    assert not IS_SQLITE or _sqlite_write_lock_free()


async def test_only_the_job_leader_reconciles(fleet, monkeypatch):
    (user_id,) = await _users(fleet, 1)
    (node_id,) = await _nodes(fleet, 1)
    node = SpeedNode()
    fleet.install({node_id: node})
    await _assign(user_id, await _level(fleet, 10))
    leading = [False]
    monkeypatch.setattr(speed_reconcile, "needs_job_leader", lambda: True, raising=False)
    monkeypatch.setattr(speed_reconcile, "is_job_leader", lambda: leading[0], raising=False)
    _fast_rounds(monkeypatch)
    _start_rounds()
    try:
        await asyncio.sleep(0.5)
        while_following = list(node.requests)
        leading[0] = True
        served = await _eventually(lambda: node.requests, 3.0)
    finally:
        await speed_reconcile.stop_speed_reconcile()

    assert while_following == []
    assert served


class NodeThatCannotSave(SpeedNode):
    async def set_user_speeds(self, request, timeout=None):
        sent = [(entry.email, entry.down_bps, entry.up_bps, entry.revision) for entry in request.entries]
        self.requests.append((sent, request.replace_all, request.snapshot_revision))
        raise NodeAPIError(500, "speed caps could not be saved")


async def test_a_snapshot_that_keeps_failing_waits_longer_before_each_rebuild(fleet):
    users = await _users(fleet, 3)
    (node_id,) = await _nodes(fleet, 1)
    node = NodeThatCannotSave()
    fleet.install({node_id: node})
    level = await _level(fleet, 10)
    for user_id in users:
        await _assign(user_id, level)

    attempts = []
    for _ in range(12):
        await speed_push.run_speed_reconcile()
        attempts.append(len(node.requests))
        fleet.advance(10)

    assert attempts == [1, 1, 1, 2, 2, 2, 2, 2, 2, 3, 3, 3]
    assert all(replace_all for _, replace_all, _ in node.requests)


def test_a_failing_snapshot_holds_back_heals_but_not_a_fresh_connect(monkeypatch):
    clock = [1_000.0]
    monkeypatch.setattr(speed_push, "monotonic", lambda: clock[0])
    state = speed_push.DeliveryState()
    state.owe_heal(3, 99)
    state.snapshot_failed(3)

    assert not state.heal_ready(3)
    assert not state.needs_snapshot(3)
    state.requested.add(3)
    assert state.needs_snapshot(3)
    clock[0] += speed_crud.BACKOFF_BASE_SECONDS
    assert state.heal_ready(3)
