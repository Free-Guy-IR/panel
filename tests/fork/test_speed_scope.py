import asyncio

import pytest
from fastapi import status

from app.db.models import Node
from app.fork.crud import speed as speed_crud
from app.fork.operation import speed_push
from tests.api import TestSession, client
from tests.api.helpers import auth_headers, create_core, create_user, delete_core, delete_user
from tests.fork.speed_helpers import SpeedNode, assign, create_level, delete_level, drop_rows, seed_nodes, user_speed
from tests.fork.test_speed_delivery import _level, _nodes, _states, _users

TAG_A = "VMess TCP"
TAG_B = "VLESS TCP REALITY"


@pytest.fixture
def pushed(monkeypatch):
    batches: list[list] = []
    monkeypatch.setattr(speed_push, "schedule_push", batches.append)
    return batches


def _assign_scoped(access_token: str, username: str, level_id: int | None, scope: dict | None):
    body = {"level_id": level_id}
    if scope is not None:
        body["scope"] = scope
    return client.put(f"/api/fork/users/{username}/speed-level", headers=auth_headers(access_token), json=body)


def test_a_scope_reaches_the_api_and_every_change_of_it_is_a_new_revision(access_token, pushed):
    core = create_core(access_token)
    node_ids = asyncio.run(seed_nodes(2))
    level = create_level(access_token, down_mbps=10)
    user = create_user(access_token)
    try:
        scoped = _assign_scoped(
            access_token, user["username"], level["id"], {"node_ids": [node_ids[0]], "inbound_tags": [TAG_B, TAG_A]}
        )
        assert scoped.status_code == status.HTTP_200_OK, scoped.text
        body = scoped.json()
        assert body["scope"] == {"node_ids": [node_ids[0]], "inbound_tags": sorted([TAG_A, TAG_B])}
        assert [row["node_id"] for row in body["per_node"] if row["node_id"] in node_ids] == [node_ids[0]]
        (entry,) = pushed[-1]
        assert (entry.nodes, entry.inbound_tags) == (frozenset({node_ids[0]}), tuple(sorted([TAG_A, TAG_B])))

        pushed.clear()
        again = _assign_scoped(
            access_token, user["username"], level["id"], {"node_ids": [node_ids[0]], "inbound_tags": [TAG_A, TAG_B]}
        )
        assert again.json()["cap_revision"] == body["cap_revision"]
        assert pushed == []

        narrowed = _assign_scoped(
            access_token, user["username"], level["id"], {"node_ids": [node_ids[0]], "inbound_tags": [TAG_A]}
        ).json()
        assert narrowed["cap_revision"] > body["cap_revision"]
        assert narrowed["scope"] == {"node_ids": [node_ids[0]], "inbound_tags": [TAG_A]}

        everywhere = _assign_scoped(access_token, user["username"], level["id"], None).json()
        assert everywhere["cap_revision"] > narrowed["cap_revision"]
        assert everywhere["scope"] == {"node_ids": None, "inbound_tags": None}
        assert set(node_ids) <= {row["node_id"] for row in everywhere["per_node"]}
    finally:
        assign(access_token, user["username"], None)
        delete_user(access_token, user["username"])
        delete_level(access_token, level["id"])
        asyncio.run(drop_rows(Node, node_ids))
        delete_core(access_token, core["id"])


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        ({"node_ids": []}, status.HTTP_422_UNPROCESSABLE_CONTENT),
        ({"inbound_tags": []}, status.HTTP_422_UNPROCESSABLE_CONTENT),
        ({"inbound_tags": [""]}, status.HTTP_422_UNPROCESSABLE_CONTENT),
        ({"node_ids": [987_654_321]}, status.HTTP_404_NOT_FOUND),
        ({"inbound_tags": ["no such entry point anywhere"]}, status.HTTP_400_BAD_REQUEST),
    ],
)
def test_a_scope_is_checked_before_anything_is_written(access_token, pushed, scope, expected):
    level = create_level(access_token)
    user = create_user(access_token)
    try:
        refused = _assign_scoped(access_token, user["username"], level["id"], scope)

        assert refused.status_code == expected, refused.text
        assert user_speed(access_token, user["username"])["level"] is None
        assert pushed == []
    finally:
        delete_user(access_token, user["username"])
        delete_level(access_token, level["id"])


def test_a_refused_scope_names_what_was_not_found_in_the_words_the_dashboard_reads(access_token, pushed):
    core = create_core(access_token)
    level = create_level(access_token)
    user = create_user(access_token)
    try:
        missing = _assign_scoped(access_token, user["username"], level["id"], {"node_ids": [987_654_322, 987_654_321]})
        unknown = _assign_scoped(
            access_token, user["username"], level["id"], {"inbound_tags": ["zz no such tag", TAG_A, "aa no such tag"]}
        )

        assert (missing.status_code, missing.json()["detail"]) == (
            status.HTTP_404_NOT_FOUND,
            "Node not found: 987654321, 987654322",
        )
        assert (unknown.status_code, unknown.json()["detail"]) == (
            status.HTTP_400_BAD_REQUEST,
            "Unknown inbound tag: aa no such tag, zz no such tag",
        )
        assert user_speed(access_token, user["username"])["level"] is None
        assert pushed == []
    finally:
        delete_user(access_token, user["username"])
        delete_level(access_token, level["id"])
        delete_core(access_token, core["id"])


def test_deleting_the_last_chosen_node_leaves_an_empty_scope_not_every_node(access_token, pushed):
    node_ids = asyncio.run(seed_nodes(2))
    level = create_level(access_token)
    user = create_user(access_token)
    try:
        assert (
            _assign_scoped(access_token, user["username"], level["id"], {"node_ids": [node_ids[0]]}).status_code == 200
        )

        asyncio.run(drop_rows(Node, [node_ids[0]]))

        seen = user_speed(access_token, user["username"])
        assert seen["scope"] == {"node_ids": [], "inbound_tags": None}
        assert [row for row in seen["per_node"] if row["node_id"] in node_ids] == []
    finally:
        assign(access_token, user["username"], None)
        delete_user(access_token, user["username"])
        delete_level(access_token, level["id"])
        asyncio.run(drop_rows(Node, node_ids))


async def _assign_scope(user_id: int, level, scope: speed_crud.Scope):
    async with TestSession() as db:
        entries = await speed_crud.assign_level(db, user_id, level, scope)
        await db.commit()
    return entries


async def test_a_scoped_push_caps_the_chosen_nodes_and_clears_the_rest(fleet):
    (user_id,) = await _users(fleet, 1)
    chosen, other = await _nodes(fleet, 2)
    nodes = {chosen: SpeedNode(), other: SpeedNode()}
    fleet.install(nodes)
    for node_id in nodes:
        fleet.reconciled(node_id)
    entries = await _assign_scope(user_id, await _level(fleet, 10), speed_crud.Scope(frozenset({chosen}), ("b", "a")))

    await speed_push.push_entries(entries)

    email, revision = str(user_id), entries[0].revision
    assert nodes[chosen].requests == [([(email, 10_000_000, 0, revision)], False, 0)]
    assert nodes[chosen].tags == [{email: ("a", "b")}]
    assert nodes[other].requests == [([(email, 0, 0, revision)], False, 0)]
    assert nodes[other].tags == [{email: ()}]
    assert nodes[chosen].model.scoped() == {email: (10_000_000, 0, ("a", "b"))}
    assert nodes[other].model.scoped() == {}
    states = await _states([chosen, other], [user_id])
    assert states[(chosen, user_id)].state == "applied"
    assert states[(other, user_id)].confirmed_revision == revision


async def test_each_node_snapshot_lists_only_the_users_in_its_scope(fleet):
    scoped, everywhere = await _users(fleet, 2)
    chosen, other = await _nodes(fleet, 2)
    nodes = {chosen: SpeedNode(), other: SpeedNode()}
    fleet.install(nodes)
    level = await _level(fleet, 10)
    await _assign_scope(scoped, level, speed_crud.Scope(frozenset({chosen}), ("a",)))
    await _assign_scope(everywhere, level, speed_crud.EVERYWHERE)

    await speed_push.run_speed_reconcile()

    ours = {str(scoped), str(everywhere)}
    on_chosen = {k: v for k, v in nodes[chosen].model.scoped().items() if k in ours}
    on_other = {k: v for k, v in nodes[other].model.scoped().items() if k in ours}
    assert on_chosen == {str(scoped): (10_000_000, 0, ("a",)), str(everywhere): (10_000_000, 0, ())}
    assert on_other == {str(everywhere): (10_000_000, 0, ())}
    assert all(replace_all for _, replace_all, _ in nodes[chosen].requests + nodes[other].requests)


async def test_the_same_revision_with_other_entry_points_is_stale_and_healed(fleet):
    (user_id,) = await _users(fleet, 1)
    (node_id,) = await _nodes(fleet, 1)
    node = SpeedNode()
    fleet.install({node_id: node})
    fleet.reconciled(node_id)
    async with TestSession() as db:
        collision = await speed_crud.read_commit_revision(db) + 1
    node.model.caps[str(user_id)] = (10_000_000, 0, collision, ("x",))

    entries = await _assign_scope(user_id, await _level(fleet, 10), speed_crud.Scope(None, ("a",)))
    assert entries[0].revision == collision
    await speed_push.push_entries(entries)

    assert [replace_all for _, replace_all, _ in node.requests] == [False, True]
    assert node.model.scoped()[str(user_id)] == (10_000_000, 0, ("a",))
    assert (await _states([node_id], [user_id]))[(node_id, user_id)].state == "applied"


async def test_moving_the_scope_off_a_node_lifts_the_cap_there(fleet):
    (user_id,) = await _users(fleet, 1)
    kept, dropped = await _nodes(fleet, 2)
    nodes = {kept: SpeedNode(), dropped: SpeedNode()}
    fleet.install(nodes)
    for node_id in nodes:
        fleet.reconciled(node_id)
    level = await _level(fleet, 10)
    await speed_push.push_entries(await _assign_scope(user_id, level, speed_crud.EVERYWHERE))
    assert nodes[dropped].model.capped(str(user_id))

    narrowed = await _assign_scope(user_id, level, speed_crud.Scope(frozenset({kept}), ()))
    await speed_push.push_entries(narrowed)

    assert nodes[kept].model.capped(str(user_id))
    assert not nodes[dropped].model.capped(str(user_id))
    states = await _states([kept, dropped], [user_id])
    assert states[(dropped, user_id)].confirmed_revision == narrowed[0].revision


async def test_deleting_the_last_chosen_node_lifts_the_cap_from_every_node(fleet):
    (user_id,) = await _users(fleet, 1)
    chosen, other = await _nodes(fleet, 2)
    survivor = SpeedNode()
    fleet.install({other: survivor})
    await _assign_scope(user_id, await _level(fleet, 10), speed_crud.Scope(frozenset({chosen}), ()))

    await drop_rows(Node, [chosen])
    await speed_push.run_speed_reconcile()

    async with TestSession() as db:
        view = await speed_crud.user_cap_view(db, user_id, {})
    assert view.scope == speed_crud.Scope(frozenset(), ())
    assert view.per_node == []
    assert survivor.requests and survivor.requests[-1][1] is True
    assert not survivor.model.capped(str(user_id))


async def test_an_old_bridge_holds_entry_point_scopes_back_as_not_supported(fleet, monkeypatch):
    tagged, plain = await _users(fleet, 2)
    (node_id,) = await _nodes(fleet, 1)
    node = SpeedNode()
    fleet.install({node_id: node})
    fleet.reconciled(node_id)
    monkeypatch.setattr(speed_push, "bridge_speaks_entry_points", lambda: False)
    level = await _level(fleet, 10)
    entries = await _assign_scope(tagged, level, speed_crud.Scope(None, ("a",)))
    entries += await _assign_scope(plain, level, speed_crud.EVERYWHERE)

    await speed_push.push_entries(entries)

    assert node.emails() == [str(plain)]
    states = await _states([node_id], [tagged, plain])
    assert (states[(node_id, tagged)].state, states[(node_id, tagged)].reason) == (
        "not_supported",
        speed_push.NO_ENTRY_POINT_SUPPORT,
    )
    assert states[(node_id, plain)].state == "applied"
