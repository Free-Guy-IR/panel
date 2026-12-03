import asyncio

import pytest
from fastapi import status

from app.db.crud.user import get_user
from app.fork.crud import speed as speed_crud
from app.fork.models.speed import CapState
from app.fork.operation import speed_push
from app.fork.speed_rule_schemas import RulePayload
from app.models.admin import AdminDetails, AdminRoleData
from app.node import sync as node_sync
from app.node.user import node_payload_signature
from tests.a1_bridge_harness import concurrent_sessions
from tests.api import TestSession
from tests.api.helpers import create_core, delete_core, unique_name
from tests.api.sample_data import XRAY_CONFIG
from tests.fork.speed_helpers import commit_revision
from tests.fork.speed_rule_helpers import (
    EVERY_DAY,
    MISSING_ID,
    RULE_NOT_FOUND,
    RuleWorld,
    get_rule,
    group_caps,
    marker,
    members,
    put_rule,
    remove_rule,
    rule_body,
    rule_groups,
    rule_nodes,
    seed_applied,
    settle_marker,
    status_rows,
    stored_rule,
)

OWNER = AdminDetails(id=1, username="racing-owner", role=AdminRoleData(id=1, name="owner", is_owner=True))


@pytest.fixture(autouse=True)
def pushed(monkeypatch):
    batches: list = []
    monkeypatch.setattr(speed_push, "schedule_push", batches.append)
    return batches


def record_user_sync(monkeypatch) -> list[str]:
    dispatched: list[str] = []

    async def one(proto_user):
        dispatched.append(proto_user.email)

    async def many(proto_users, *, await_dispatch=False):
        dispatched.extend(proto_user.email for proto_user in proto_users)

    monkeypatch.setattr(node_sync, "_dispatch_user_update", one)
    monkeypatch.setattr(node_sync, "_dispatch_users_update", many)
    return dispatched


@pytest.fixture
def world(access_token):
    holder = RuleWorld(access_token)
    try:
        yield holder
    finally:
        holder.close()


async def _snapshot(node_id: int) -> dict[str, tuple[int, int, tuple[str, ...]]]:
    async with TestSession() as db:
        _, entries = await speed_crud.speed_snapshot(db, node_id)
    return {entry.email: (entry.down_bps, entry.up_bps, entry.inbound_tags) for entry in entries}


def snapshot(node_id: int) -> dict[str, tuple[int, int, tuple[str, ...]]]:
    return asyncio.run(_snapshot(node_id))


def _signature(username: str):
    async def _read():
        async with TestSession() as db:
            return await node_payload_signature(await get_user(db, username))

    return asyncio.run(_read())


def _same(rule: dict, body: dict) -> None:
    stored = stored_rule(rule["id"])
    assert (stored.name, stored.level_id, stored.enabled) == (body["name"], body["level_id"], body.get("enabled", True))
    assert rule_groups(rule["id"]) == set(body["group_ids"])


def test_a_level_change_restamps_every_member_at_one_revision_and_fans_out(access_token, world, pushed, monkeypatch):
    old = world.level(down_mbps=50)
    new = world.level(down_mbps=20)
    group = world.group()
    users = [world.user(group) for _ in range(3)]
    rule = world.rule(old["id"], [group])
    signatures = {user["username"]: _signature(user["username"]) for user in users}
    user_sync = record_user_sync(monkeypatch)
    settle_marker()
    before = commit_revision()

    edited = put_rule(access_token, rule["id"], rule_body(new["id"], [group], name=rule["name"]))

    assert edited.status_code == status.HTTP_200_OK, edited.text
    revision = commit_revision()
    assert revision == before + 1
    body = edited.json()
    assert (body["level"]["id"], body["level"]["down_mbps"], body["state_revision"]) == (new["id"], 20, revision)
    assert stored_rule(rule["id"]).state_revision == revision
    assert group_caps([user["id"] for user in users]) == {user["id"]: revision for user in users}
    assert marker() == revision
    assert pushed == []
    assert get_rule(access_token, rule["id"]).status_code == status.HTTP_200_OK
    assert user_sync == []
    assert {user["username"]: _signature(user["username"]) for user in users} == signatures


def test_adding_a_group_adds_its_members_and_removing_it_releases_those_no_other_rule_holds(access_token, world):
    level = world.level()
    first = world.group()
    second = world.group()
    elsewhere = world.group()
    stays = world.user(first)
    joiner = world.user(second)
    both = world.user(second, elsewhere)
    node = world.node()
    world.rule(level["id"], [elsewhere])
    rule = world.rule(level["id"], [first])

    added = put_rule(access_token, rule["id"], rule_body(level["id"], [first, second], name=rule["name"]))

    assert added.status_code == status.HTTP_200_OK, added.text
    grown = commit_revision()
    assert members(rule["id"]) == {stays["id"], joiner["id"], both["id"]}
    assert added.json()["members"] == 3
    assert group_caps([stays["id"], joiner["id"], both["id"]]) == {
        stays["id"]: grown,
        joiner["id"]: grown,
        both["id"]: grown,
    }
    seed_applied(node, [stays["id"], joiner["id"], both["id"]], grown)

    removed = put_rule(access_token, rule["id"], rule_body(level["id"], [first], name=rule["name"]))

    assert removed.status_code == status.HTTP_200_OK, removed.text
    shrunk = commit_revision()
    assert shrunk == grown + 1
    assert members(rule["id"]) == {stays["id"]}
    assert group_caps([stays["id"], joiner["id"], both["id"]]) == {stays["id"]: shrunk, both["id"]: shrunk}
    rows = status_rows([node], [stays["id"], joiner["id"], both["id"]])
    released = rows[(node, joiner["id"])]
    assert (released.state, released.revision, released.reason) == (
        CapState.not_applied,
        shrunk,
        speed_crud.REMOVAL_PENDING,
    )
    assert rows[(node, both["id"])].reason != speed_crud.REMOVAL_PENDING
    assert marker() == shrunk


def test_a_rename_alone_makes_no_counter_step_and_no_fan_out(access_token, world):
    level = world.level()
    group = world.group()
    world.user(group)
    window = {"mode": "window", "start": "08:00", "end": "01:00"}
    rule = world.rule(level["id"], [group], schedule=window)
    settle_marker()
    before = commit_revision()
    raised = marker()
    body = rule_body(level["id"], [group], schedule={**window, "days": EVERY_DAY, "timezone": "Asia/Tehran"})

    renamed = put_rule(access_token, rule["id"], body)

    assert renamed.status_code == status.HTTP_200_OK, renamed.text
    assert renamed.json()["name"] == body["name"]
    assert renamed.json()["state_revision"] == rule["state_revision"]
    assert commit_revision() == before
    assert marker() == raised
    assert stored_rule(rule["id"]).name == body["name"]


def test_a_pause_drops_the_members_from_the_next_snapshot_and_a_resume_brings_them_back(access_token, world):
    level = world.level(down_mbps=30)
    group = world.group()
    capped = {str(world.user(group)["id"]) for _ in range(2)}
    node = world.node()
    rule = world.rule(level["id"], [group])
    assert {email: snapshot(node).get(email) for email in capped} == {email: (30_000_000, 0, ()) for email in capped}

    paused = put_rule(access_token, rule["id"], rule_body(level["id"], [group], name=rule["name"], enabled=False))

    assert paused.status_code == status.HTTP_200_OK, paused.text
    stopped = commit_revision()
    assert (paused.json()["enabled"], paused.json()["active_now"], paused.json()["active_applied"]) == (
        False,
        False,
        False,
    )
    assert paused.json()["state_revision"] == stopped
    assert stored_rule(rule["id"]).active is False
    assert capped.isdisjoint(snapshot(node))
    assert marker() == stopped

    resumed = put_rule(access_token, rule["id"], rule_body(level["id"], [group], name=rule["name"], enabled=True))

    assert resumed.status_code == status.HTTP_200_OK, resumed.text
    assert (resumed.json()["active_now"], resumed.json()["active_applied"]) == (True, True)
    assert stored_rule(rule["id"]).active is True
    assert {email: snapshot(node).get(email) for email in capped} == {email: (30_000_000, 0, ()) for email in capped}
    assert marker() == commit_revision()


def test_a_delete_releases_every_member_and_fans_out(access_token, world, pushed):
    level = world.level()
    group = world.group()
    users = [world.user(group) for _ in range(2)]
    node = world.node()
    rule = world.rule(level["id"], [group], scope={"node_ids": [node]})
    seed_applied(node, [user["id"] for user in users], rule["state_revision"])
    settle_marker()
    before = commit_revision()

    deleted = remove_rule(access_token, rule["id"])

    assert (deleted.status_code, deleted.json()) == (status.HTTP_200_OK, {"id": rule["id"]})
    revision = commit_revision()
    assert revision == before + 1
    assert marker() == revision
    assert stored_rule(rule["id"]) is None
    assert members(rule["id"]) == set()
    assert rule_groups(rule["id"]) == set()
    assert rule_nodes(rule["id"]) == set()
    assert group_caps([user["id"] for user in users]) == {}
    rows = status_rows([node], [user["id"] for user in users])
    assert {(row.state, row.revision, row.reason) for row in rows.values()} == {
        (CapState.not_applied, revision, speed_crud.REMOVAL_PENDING)
    }
    assert pushed == []
    again = remove_rule(access_token, rule["id"])
    missing = remove_rule(access_token, MISSING_ID)
    assert [again.status_code, missing.status_code] == [status.HTTP_404_NOT_FOUND] * 2
    assert {again.json()["detail"], missing.json()["detail"]} == {RULE_NOT_FOUND}
    assert get_rule(access_token, rule["id"]).status_code == status.HTTP_404_NOT_FOUND


async def _race(rule_id: int, bodies: list[dict]):
    from app.fork.routers.speed_rules import edit_speed_rule

    async with concurrent_sessions() as sessions:

        async def edit(body: dict):
            async with sessions() as db:
                return await edit_speed_rule(rule_id, RulePayload.model_validate(body), db=db, admin=OWNER)

        return await asyncio.gather(*(edit(body) for body in bodies), return_exceptions=True)


def test_two_racing_edits_leave_the_rule_equal_to_one_of_them_never_a_mix(access_token, world):
    fast = world.level(down_mbps=40)
    slow = world.level(down_mbps=8)
    left = world.group()
    right = world.group()
    on_left = world.user(left)
    on_right = world.user(right)
    rule = world.rule(fast["id"], [left])
    bodies = [
        rule_body(fast["id"], [left], enabled=True),
        rule_body(slow["id"], [right], enabled=False, schedule={"mode": "window", "start": "02:00", "end": "03:00"}),
    ]

    results = asyncio.run(_race(rule["id"], bodies))

    assert all(not isinstance(result, BaseException) for result in results), results
    stored = stored_rule(rule["id"])
    winner = next(body for body in bodies if body["name"] == stored.name)
    _same(rule, winner)
    expected_schedule = "window" if winner is bodies[1] else "always"
    assert stored.schedule_mode == expected_schedule
    assert members(rule["id"]) == ({on_left["id"]} if winner is bodies[0] else {on_right["id"]})


def _core_serving(access_token: str, tag: str) -> dict:
    template = next(inbound for inbound in XRAY_CONFIG["inbounds"] if inbound["tag"] == "VMess TCP")
    return create_core(access_token, config={**XRAY_CONFIG, "inbounds": [{**template, "tag": tag}]}, fallbacks=[])


def test_a_rule_whose_config_disappeared_can_still_be_paused_and_resumed_and_keeps_it(access_token, world):
    tag = unique_name("gone-inbound")
    level = world.level()
    group = world.group()
    world.user(group)
    core = _core_serving(access_token, tag)
    try:
        rule = world.rule(level["id"], [group], scope={"inbound_tags": [tag]})
    finally:
        delete_core(access_token, core["id"])

    def body(enabled: bool) -> dict:
        return rule_body(level["id"], [group], name=rule["name"], scope={"inbound_tags": [tag]}, enabled=enabled)

    paused = put_rule(access_token, rule["id"], body(False))
    resumed = put_rule(access_token, rule["id"], body(True))

    assert paused.status_code == status.HTTP_200_OK, paused.text
    assert (paused.json()["enabled"], paused.json()["active_applied"]) == (False, False)
    assert resumed.status_code == status.HTTP_200_OK, resumed.text
    assert (resumed.json()["enabled"], resumed.json()["active_applied"]) == (True, True)
    assert resumed.json()["scope"] == {"node_ids": None, "inbound_tags": [tag]}
    assert {"kind": "unknown_tags", "rule_id": None, "node_ids": None, "tags": [tag]} in resumed.json()["warnings"]
    assert stored_rule(rule["id"]).inbound_tags == [tag]
