import asyncio

import pytest
from fastapi import status
from PasarGuardNodeBridge import Health, NodeAPIError

from app.db.models import Node
from app.fork.crud import speed as speed_crud
from app.fork.operation import speed_push
from app.node import node_manager
from tests.a1_bridge_harness import isolate_node_manager
from tests.api import GetTestDB, client, engine as test_engine
from tests.api.helpers import auth_headers, create_user, delete_user
from tests.api.scoped_admin import ScopedAdmin
from tests.fork.speed_helpers import (
    SpeedNode,
    assign,
    create_level,
    delete_level,
    drop_rows,
    seed_nodes,
    use_contract_messages,
    use_speed_db,
)
from tests.fork.test_speed_reconcile_rounds import _bridge_node, _closed_port

OWN_USERS_ONLY = {"users": {"create": True, "read": {"scope": 1}, "update": {"scope": 1}}}
USERS_AND_NODE_NAMES = {"users": {"read": {"scope": 2}}, "nodes": {"read_simple": True}}
USERS_AND_NODES = {"users": {"read": {"scope": 2}}, "nodes": {"read": True}}
STATE_FIELDS = ("state", "reason", "confirmed_at", "uncapped_backends")


class NodeThatTimesOut(SpeedNode):
    def __init__(self, port: int):
        super().__init__()
        self.port = port

    async def set_user_speeds(self, request, timeout=None):
        raise NodeAPIError(-1, f"Request to 127.0.0.1:{self.port} timed out")


async def _push_through_a_real_bridge(port: int, node_id: int, entry) -> None:
    real = _bridge_node(port)
    await real.set_health(Health.HEALTHY)
    with pytest.MonkeyPatch.context() as isolated:
        isolate_node_manager(isolated, node_manager, {node_id: real})
        try:
            await speed_push.push_entries([entry])
        finally:
            real._close_chan()
            await real._json_client.close()


async def _push_through_a_fake_node(port: int, node_id: int, entry) -> None:
    with pytest.MonkeyPatch.context() as isolated:
        isolate_node_manager(isolated, node_manager, {node_id: NodeThatTimesOut(port)})
        await speed_push.push_entries([entry])


@pytest.fixture(params=[_push_through_a_real_bridge, _push_through_a_fake_node], ids=["real-bridge", "fake-node"])
def unreachable_node(request, monkeypatch):
    use_contract_messages(monkeypatch)
    monkeypatch.setattr(speed_push, "schedule_push", lambda entries: None)
    use_speed_db(monkeypatch, GetTestDB, test_engine)
    monkeypatch.setattr(speed_push, "_state", speed_push.DeliveryState())
    node_ids = asyncio.run(seed_nodes(2))
    port = _closed_port()

    def deliver(user_id: int, revision: int, down_mbps: int) -> None:
        entry = speed_crud.cap_entry(user_id, revision, down_mbps, None)
        asyncio.run(request.param(port, node_ids[0], entry))

    yield node_ids, port, deliver
    asyncio.run(drop_rows(Node, node_ids))


def _rows(token: str, username: str, node_ids: list[int]) -> dict[int, dict]:
    seen = client.get(f"/api/fork/users/{username}/speed", headers=auth_headers(token))
    assert seen.status_code == status.HTTP_200_OK, seen.text
    return {row["node_id"]: row for row in seen.json()["per_node"] if row["node_id"] in node_ids}


def test_a_users_only_admin_gets_node_ids_without_names_states_or_the_node_error(access_token, unreachable_node):
    node_ids, port, deliver = unreachable_node
    level = create_level(access_token)
    admin = ScopedAdmin(access_token, OWN_USERS_ONLY)
    own = create_user(admin.token)
    try:
        assigned = assign(admin.token, own["username"], level["id"])
        assert assigned.status_code == status.HTTP_200_OK, assigned.text
        deliver(own["id"], assigned.json()["cap_revision"], level["down_mbps"])

        assert client.get("/api/nodes", headers=auth_headers(admin.token)).status_code == status.HTTP_403_FORBIDDEN
        hidden = _rows(admin.token, own["username"], node_ids)
        shown = _rows(access_token, own["username"], node_ids)

        assert set(hidden) == set(node_ids)
        assert all(row["node_name"] is None for row in hidden.values())
        assert all(row[field] is None for row in hidden.values() for field in STATE_FIELDS)
        assert all(row["node_name"] is None and row["state"] is None for row in assigned.json()["per_node"])
        assert shown[node_ids[0]]["reason"] == speed_push.NODE_UNREACHABLE
        assert str(port) not in shown[node_ids[0]]["reason"]
        assert "127.0.0.1" not in shown[node_ids[0]]["reason"]
    finally:
        assign(access_token, own["username"], None)
        delete_user(access_token, own["username"])
        admin.close()
        delete_level(access_token, level["id"])


@pytest.mark.parametrize(
    ("permissions", "names", "states"), [(USERS_AND_NODE_NAMES, True, False), (USERS_AND_NODES, True, True)]
)
def test_node_names_need_read_simple_and_node_states_need_read(
    access_token, unreachable_node, permissions, names, states
):
    node_ids, _, deliver = unreachable_node
    level = create_level(access_token)
    user = create_user(access_token)
    admin = ScopedAdmin(access_token, permissions)
    try:
        assigned = assign(access_token, user["username"], level["id"]).json()
        deliver(user["id"], assigned["cap_revision"], level["down_mbps"])

        rows = _rows(admin.token, user["username"], node_ids)

        assert set(rows) == set(node_ids)
        assert all((row["node_name"] is not None) is names for row in rows.values())
        assert all((row["state"] is not None) is states for row in rows.values())
        if states:
            assert rows[node_ids[0]]["reason"] == speed_push.NODE_UNREACHABLE
            assert rows[node_ids[0]]["uncapped_backends"] == []
        else:
            assert all(row[field] is None for row in rows.values() for field in STATE_FIELDS)
    finally:
        assign(access_token, user["username"], None)
        delete_user(access_token, user["username"])
        admin.close()
        delete_level(access_token, level["id"])
