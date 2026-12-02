import asyncio

import pytest
from fastapi import status

from app.db.models import Node
from app.fork.operation import speed_push
from tests.api import client
from tests.api.helpers import auth_headers, create_core, create_user, delete_core, delete_user
from tests.api.scoped_admin import ScopedAdmin
from tests.fork.speed_helpers import assign, create_level, delete_level, drop_rows, seed_nodes, user_speed

KNOWN_TAG = "VMess TCP"
UNKNOWN_TAG = "no such entry point to probe"
MISSING_NODE = 987_654_329
EDIT_EVERY_USER = {"users": {"read": {"scope": 2}, "update": {"scope": 2}}}
PICK_NODES_SIMPLE = {**EDIT_EVERY_USER, "nodes": {"read_simple": True}}
PICK_NODES = {**EDIT_EVERY_USER, "nodes": {"read": True}}
PICK_CONFIGS = {**EDIT_EVERY_USER, "hosts": {"read": True}}


@pytest.fixture(autouse=True)
def no_push(monkeypatch):
    monkeypatch.setattr(speed_push, "schedule_push", lambda entries: None)


@pytest.fixture
def world(access_token):
    core = create_core(access_token)
    node_ids = asyncio.run(seed_nodes(1))
    level = create_level(access_token)
    user = create_user(access_token)
    try:
        yield {"node": node_ids[0], "level": level["id"], "user": user["username"]}
    finally:
        assign(access_token, user["username"], None)
        delete_user(access_token, user["username"])
        delete_level(access_token, level["id"])
        asyncio.run(drop_rows(Node, node_ids))
        delete_core(access_token, core["id"])


def _assign_scoped(token: str, username: str, level_id: int, scope: dict):
    return client.put(
        f"/api/fork/users/{username}/speed-level",
        headers=auth_headers(token),
        json={"level_id": level_id, "scope": scope},
    )


def _as(access_token: str, permissions: dict, world: dict, scopes: list[dict]):
    admin = ScopedAdmin(access_token, permissions)
    try:
        return [_assign_scoped(admin.token, world["user"], world["level"], scope) for scope in scopes]
    finally:
        admin.close()


def test_without_a_node_read_scope_a_node_scope_is_refused_alike_for_existing_and_missing_nodes(access_token, world):
    existing, missing = _as(
        access_token,
        PICK_CONFIGS,
        world,
        [{"node_ids": [world["node"]]}, {"node_ids": [MISSING_NODE]}],
    )

    assert (existing.status_code, missing.status_code) == (status.HTTP_403_FORBIDDEN, status.HTTP_403_FORBIDDEN)
    assert existing.json() == missing.json()
    assert str(world["node"]) not in existing.text
    assert str(MISSING_NODE) not in missing.text
    assert user_speed(access_token, world["user"])["level"] is None


def test_without_hosts_read_an_entry_point_scope_is_refused_alike_for_known_and_unknown_tags(access_token, world):
    known, unknown = _as(
        access_token,
        PICK_NODES_SIMPLE,
        world,
        [{"inbound_tags": [KNOWN_TAG]}, {"inbound_tags": [UNKNOWN_TAG]}],
    )

    assert (known.status_code, unknown.status_code) == (status.HTTP_403_FORBIDDEN, status.HTTP_403_FORBIDDEN)
    assert known.json() == unknown.json()
    assert KNOWN_TAG not in known.text
    assert UNKNOWN_TAG not in unknown.text
    assert user_speed(access_token, world["user"])["level"] is None


def test_a_mixed_scope_is_refused_before_the_node_lookup_when_hosts_read_is_missing(access_token, world):
    (refused,) = _as(
        access_token,
        PICK_NODES,
        world,
        [{"node_ids": [MISSING_NODE], "inbound_tags": [KNOWN_TAG]}],
    )

    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert str(MISSING_NODE) not in refused.text
    assert user_speed(access_token, world["user"])["level"] is None


@pytest.mark.parametrize("node_reader", [PICK_NODES_SIMPLE, PICK_NODES], ids=["nodes.read_simple", "nodes.read"])
def test_an_admin_who_may_pick_servers_and_configs_keeps_todays_answers(access_token, world, node_reader):
    permissions = {**node_reader, "hosts": {"read": True}}
    missing, unknown, scoped = _as(
        access_token,
        permissions,
        world,
        [
            {"node_ids": [MISSING_NODE]},
            {"inbound_tags": [UNKNOWN_TAG]},
            {"node_ids": [world["node"]], "inbound_tags": [KNOWN_TAG]},
        ],
    )

    assert (missing.status_code, missing.json()["detail"]) == (
        status.HTTP_404_NOT_FOUND,
        f"Node not found: {MISSING_NODE}",
    )
    assert (unknown.status_code, unknown.json()["detail"]) == (
        status.HTTP_400_BAD_REQUEST,
        f"Unknown inbound tag: {UNKNOWN_TAG}",
    )
    assert scoped.status_code == status.HTTP_200_OK, scoped.text
    assert scoped.json()["scope"] == {"node_ids": [world["node"]], "inbound_tags": [KNOWN_TAG]}
