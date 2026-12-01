import asyncio
import logging
import socket
from unittest.mock import patch

from PasarGuardNodeBridge import Health, NodeAPIError
from PasarGuardNodeBridge.grpclib import Node as GrpcNode
from PasarGuardNodeBridge.storage import InMemoryUserSyncStore

from app.fork.crud import speed as speed_crud
from app.fork.jobs import speed_reconcile
from app.fork.operation import speed_push
from tests.fork.speed_helpers import SpeedNode
from tests.fork.test_speed_delivery import _assign, _level, _nodes, _users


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
    monkeypatch.setattr(speed_push, "NODE_RECONCILE_TIMEOUT_SECONDS", 1.0, raising=False)


def _start_rounds() -> None:
    speed_reconcile._reconcile_tasks.append(asyncio.create_task(speed_reconcile._reconcile_forever()))


async def test_a_node_stuck_behind_its_bridge_lock_does_not_hold_back_the_others(fleet, monkeypatch):
    (user_id,) = await _users(fleet, 1)
    stuck_id, other_id = await _nodes(fleet, 2)
    stuck = _bridge_node(_closed_port())
    await stuck.set_health(Health.HEALTHY)
    other = SpeedNode()
    fleet.install({stuck_id: stuck, other_id: other})
    await _assign(user_id, await _level(fleet, 10))
    _fast_rounds(monkeypatch)
    await stuck._node_lock.acquire()
    _start_rounds()
    try:
        served = await _eventually(lambda: other.requests, 3.0)
    finally:
        stuck._node_lock.release()
        await speed_reconcile.stop_speed_reconcile()
        stuck._close_chan()
        await stuck._json_client.close()

    assert served
    assert other.requests[0][1] is True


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
