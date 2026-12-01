import asyncio

import pytest
from fastapi import status

from app.db.crud.user import get_user
from app.db.models import Node
from app.fork.operation import speed_push
from app.node import node_manager, sync as node_sync
from app.node.user import node_payload_signature
from tests.api import GetTestDB, TestSession, client
from tests.api.helpers import (
    auth_headers,
    create_core,
    create_group,
    create_user,
    delete_core,
    delete_group,
    delete_user,
)
from tests.fork.speed_helpers import (
    SpeedNode,
    assign,
    create_level,
    delete_level,
    drop_rows,
    seed_nodes,
    use_contract_messages,
    user_speed,
    wait_for,
)


def _signature(username: str):
    async def _read():
        async with TestSession() as db:
            return await node_payload_signature(await get_user(db, username))

    return asyncio.run(_read())


def _entries_for(node: SpeedNode, email: str) -> list[tuple[str, int, int, int]]:
    return [entry for entries, _, _ in node.requests for entry in entries if entry[0] == email]


class Scheduled:
    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch
        self.batches: list[list] = []
        monkeypatch.setattr(speed_push, "schedule_push", self.batches.append)

    def deliver(self) -> None:
        while self.batches:
            entries = self.batches.pop(0)
            self.monkeypatch.setattr(speed_push, "_state", speed_push.DeliveryState())
            asyncio.run(speed_push.push_entries(entries))


@pytest.fixture
def fleet(monkeypatch):
    use_contract_messages(monkeypatch)
    monkeypatch.setattr(speed_push, "GetDB", GetTestDB)
    node_ids = asyncio.run(seed_nodes(3))
    nodes = {node_ids[0]: SpeedNode(), node_ids[1]: SpeedNode(), node_ids[2]: SpeedNode(supported=False)}
    monkeypatch.setattr(node_manager, "_nodes", nodes)
    yield node_ids, nodes, Scheduled(monkeypatch)
    asyncio.run(drop_rows(Node, node_ids))


@pytest.fixture
def user_sync(monkeypatch):
    dispatched: list[str] = []

    async def one(proto_user):
        dispatched.append(proto_user.email)

    async def many(proto_users, *, await_dispatch=False):
        dispatched.extend(proto_user.email for proto_user in proto_users)

    monkeypatch.setattr(node_sync, "_dispatch_user_update", one)
    monkeypatch.setattr(node_sync, "_dispatch_users_update", many)
    return dispatched


def test_speed_changes_reach_supporting_nodes_and_never_the_user_payload(access_token, fleet, user_sync):
    node_ids, nodes, scheduled = fleet
    supporting = [nodes[node_ids[0]], nodes[node_ids[1]]]
    core = create_core(access_token)
    group = create_group(access_token)
    user = create_user(access_token, group_ids=[group["id"]])
    email = str(user["id"])
    level = create_level(access_token, down_mbps=10)
    try:
        assert wait_for(lambda: email in user_sync)
        user_sync.clear()
        before = _signature(user["username"])
        assert before[1]
        assert before[2]

        capped = assign(access_token, user["username"], level["id"]).json()
        assert len(scheduled.batches) == 1
        scheduled.deliver()
        assert all(_entries_for(node, email) for node in supporting)
        states = [
            row["state"] for row in user_speed(access_token, user["username"])["per_node"] if row["node_id"] in node_ids
        ]
        assert states == ["applied", "applied", "not_supported"]

        edited = client.put(
            f"/api/fork/speed-levels/{level['id']}",
            headers=auth_headers(access_token),
            json={"name": level["name"], "down_mbps": 20, "up_mbps": None},
        )
        assert edited.status_code == status.HTTP_200_OK, edited.text
        scheduled.deliver()
        assert all(len(_entries_for(node, email)) == 2 for node in supporting)

        cleared = assign(access_token, user["username"], None)
        assert cleared.status_code == status.HTTP_200_OK
        scheduled.deliver()
        assert all(len(_entries_for(node, email)) == 3 for node in supporting)

        for node in supporting:
            first, second, third = _entries_for(node, email)
            assert first == (email, 10_000_000, 0, capped["cap_revision"])
            assert second[:3] == (email, 20_000_000, 0)
            assert third[:3] == (email, 0, 0)
            assert capped["cap_revision"] < second[3] < third[3]
            assert all(replace_all is False for _, replace_all, _ in node.requests)
        assert nodes[node_ids[2]].requests == []

        assert _signature(user["username"]) == before
        assert email not in user_sync

        disabled = client.put(
            f"/api/user/{user['username']}", headers=auth_headers(access_token), json={"status": "disabled"}
        )
        assert disabled.status_code == status.HTTP_200_OK, disabled.text
        assert wait_for(lambda: email in user_sync)
        assert _signature(user["username"]) != before
    finally:
        assign(access_token, user["username"], None)
        delete_user(access_token, user["username"])
        delete_group(access_token, group["id"])
        delete_level(access_token, level["id"])
        delete_core(access_token, core["id"])
