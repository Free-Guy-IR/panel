import asyncio
from datetime import UTC, datetime

import pytest
from fastapi import status
from sqlalchemy import update

from app.fork.models.speed_rules import SpeedRule
from app.fork.operation import speed_push
from tests.api import TestSession
from tests.api.helpers import create_core, delete_core, unique_name
from tests.fork.speed_helpers import assign, commit_revision
from tests.fork.speed_rule_helpers import (
    LEVEL_NOT_FOUND,
    MISSING_ID,
    NAME_TAKEN,
    RULE_NOT_FOUND,
    TOO_MANY_RULES,
    RuleWorld,
    drop_groups,
    drop_nodes,
    get_rule,
    group_caps,
    list_rules,
    marker,
    members,
    post_rule,
    put_rule,
    rule_body,
    rule_count,
    rule_groups,
    settle_marker,
    stored_rule,
)

KNOWN_TAG = "VMess TCP"
UNKNOWN_TAG = "no such entry point for a rule"


@pytest.fixture(autouse=True)
def pushed(monkeypatch):
    batches: list = []
    monkeypatch.setattr(speed_push, "schedule_push", batches.append)
    return batches


@pytest.fixture
def world(access_token):
    holder = RuleWorld(access_token)
    try:
        yield holder
    finally:
        holder.close()


def _kinds(rule: dict) -> set[str]:
    return {warning["kind"] for warning in rule["warnings"]}


async def _retag(rule_id: int, tags: list[str]) -> None:
    async with TestSession() as db:
        await db.execute(update(SpeedRule).where(SpeedRule.id == rule_id).values(inbound_tags=tags))
        await db.commit()


def test_a_rule_caps_every_member_in_one_counter_step_and_answers_every_field(access_token, world, pushed):
    level = world.level(down_mbps=50)
    group = world.group()
    first, second = world.user(group), world.user(group)
    name = unique_name("Namah Day")
    settle_marker()
    before = commit_revision()

    response = post_rule(access_token, rule_body(level["id"], [group], name=f"  {name}  "))

    world.keep(response)
    assert response.status_code == status.HTTP_201_CREATED, response.text
    rule = response.json()
    revision = commit_revision()
    assert revision == before + 1
    assert rule["name"] == name
    assert rule["level"] == {"id": level["id"], "name": level["name"], "down_mbps": 50, "up_mbps": None}
    assert rule["groups"] == [{"id": group, "name": world.group_names[group]}]
    assert rule["scope"] is None
    assert rule["schedule"] == {"mode": "always", "start": None, "end": None, "days": None, "timezone": "Asia/Tehran"}
    assert rule["enabled"] is True
    assert (rule["active_now"], rule["active_applied"]) == (True, True)
    assert (rule["next_change_at"], rule["next_change_local"], rule["zone_error"]) == (None, None, None)
    assert (rule["members"], rule["overridden_by_personal"]) == (2, 0)
    assert rule["warnings"] == []
    assert rule["state_revision"] == revision
    assert datetime.fromisoformat(rule["created_at"]).utcoffset() is not None
    assert datetime.fromisoformat(rule["updated_at"]).utcoffset() is not None
    stored = stored_rule(rule["id"])
    assert (stored.active, stored.state_revision, stored.nodes_limited, stored.inbound_tags) == (
        True,
        revision,
        False,
        None,
    )
    assert rule_groups(rule["id"]) == {group}
    assert members(rule["id"]) == {first["id"], second["id"]}
    assert group_caps([first["id"], second["id"]]) == {first["id"]: revision, second["id"]: revision}
    assert marker() == revision
    assert pushed == []


def test_a_member_with_a_personal_level_counts_as_overridden_and_gets_no_group_cap(access_token, world):
    level = world.level()
    personal = world.level(down_mbps=7)
    group = world.group()
    own, ruled = world.user(group), world.user(group)
    assert assign(access_token, own["username"], personal["id"]).status_code == status.HTTP_200_OK

    rule = world.rule(level["id"], [group])

    assert (rule["members"], rule["overridden_by_personal"]) == (2, 1)
    assert members(rule["id"]) == {own["id"], ruled["id"]}
    assert set(group_caps([own["id"], ruled["id"]])) == {ruled["id"]}


def test_the_list_and_a_single_read_answer_the_same_rule_with_the_limit_and_the_panel_clock(access_token, world):
    level = world.level()
    group = world.group()
    world.user(group)
    rule = world.rule(level["id"], [group])

    response = list_rules(access_token)
    fetched = get_rule(access_token, rule["id"])
    missing = get_rule(access_token, MISSING_ID)

    assert response.status_code == status.HTTP_200_OK, response.text
    body = response.json()
    assert body["max_rules"] == 64
    panel_time = datetime.fromisoformat(body["panel_time"])
    assert panel_time.utcoffset() is not None
    assert abs((panel_time - datetime.now(UTC)).total_seconds()) < 120
    listed = [row for row in body["rules"] if row["id"] == rule["id"]]
    assert listed == [rule]
    assert fetched.status_code == status.HTTP_200_OK, fetched.text
    assert fetched.json() == rule
    assert (missing.status_code, missing.json()["detail"]) == (status.HTTP_404_NOT_FOUND, RULE_NOT_FOUND)


@pytest.mark.parametrize(
    "change",
    [
        {"name": ""},
        {"name": "   "},
        {"name": "x" * 65},
        {"level_id": 0},
        {"level_id": "1"},
        {"level_id": None},
        {"group_ids": []},
        {"group_ids": [0]},
        {"group_ids": ["1"]},
        {"group_ids": "duplicate"},
        {"group_ids": "too many"},
        {"scope": {"node_ids": []}},
        {"scope": {"inbound_tags": []}},
        {"scope": {"servers": [1]}},
        {"enabled": "yes"},
        {"extra": True},
    ],
    ids=[
        "empty name",
        "blank name",
        "long name",
        "level zero",
        "level as text",
        "no level",
        "no groups",
        "group zero",
        "group as text",
        "duplicate groups",
        "101 groups",
        "empty node list",
        "empty tag list",
        "unknown scope key",
        "enabled as text",
        "unknown field",
    ],
)
def test_invalid_rules_are_refused_before_anything_is_written(access_token, world, change):
    level = world.level()
    group = world.group()
    body = rule_body(level["id"], [group])
    if change.get("group_ids") == "duplicate":
        change = {"group_ids": [group, group]}
    elif change.get("group_ids") == "too many":
        change = {"group_ids": list(range(1, 102))}
    body.update(change)
    before = commit_revision()

    response = post_rule(access_token, body)

    world.keep(response)
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, response.text
    assert commit_revision() == before


def test_a_duplicate_name_is_refused_whatever_its_case(access_token, world):
    level = world.level()
    group = world.group()
    first = world.rule(level["id"], [group], name=unique_name("Dup"))
    other = world.rule(level["id"], [group])

    exact = post_rule(access_token, rule_body(level["id"], [group], name=first["name"]))
    folded = post_rule(access_token, rule_body(level["id"], [group], name=first["name"].upper()))
    renamed = put_rule(access_token, other["id"], rule_body(level["id"], [group], name=first["name"].lower()))

    for response in (exact, folded):
        world.keep(response)
    assert [response.status_code for response in (exact, folded, renamed)] == [status.HTTP_409_CONFLICT] * 3
    assert {response.json()["detail"] for response in (exact, folded, renamed)} == {NAME_TAKEN}
    assert stored_rule(other["id"]).name == other["name"]


def test_a_missing_level_or_group_answers_not_found_with_the_missing_ids(access_token, world):
    level = world.level()
    group = world.group()
    before = commit_revision()

    no_level = post_rule(access_token, rule_body(MISSING_ID, [group]))
    no_groups = post_rule(access_token, rule_body(level["id"], [MISSING_ID + 1, group, MISSING_ID]))

    for response in (no_level, no_groups):
        world.keep(response)
    assert (no_level.status_code, no_level.json()["detail"]) == (status.HTTP_404_NOT_FOUND, LEVEL_NOT_FOUND)
    assert (no_groups.status_code, no_groups.json()["detail"]) == (
        status.HTTP_404_NOT_FOUND,
        f"Group not found: {MISSING_ID}, {MISSING_ID + 1}",
    )
    assert commit_revision() == before


def test_the_scope_follows_the_speed_level_scope_rules(access_token, world):
    core = create_core(access_token)
    try:
        level = world.level()
        group = world.group()
        node = world.node()

        missing = post_rule(access_token, rule_body(level["id"], [group], scope={"node_ids": [MISSING_ID]}))
        unknown = post_rule(access_token, rule_body(level["id"], [group], scope={"inbound_tags": [UNKNOWN_TAG]}))
        scoped = post_rule(
            access_token,
            rule_body(level["id"], [group], scope={"node_ids": [node], "inbound_tags": [KNOWN_TAG, KNOWN_TAG]}),
        )
        tags_only = post_rule(access_token, rule_body(level["id"], [group], scope={"inbound_tags": [KNOWN_TAG]}))
        everywhere = post_rule(access_token, rule_body(level["id"], [group], scope={}))

        for response in (missing, unknown, scoped, tags_only, everywhere):
            world.keep(response)
        assert (missing.status_code, missing.json()["detail"]) == (
            status.HTTP_404_NOT_FOUND,
            f"Node not found: {MISSING_ID}",
        )
        assert (unknown.status_code, unknown.json()["detail"]) == (
            status.HTTP_400_BAD_REQUEST,
            f"Unknown inbound tag: {UNKNOWN_TAG}",
        )
        assert scoped.status_code == status.HTTP_201_CREATED, scoped.text
        assert scoped.json()["scope"] == {"node_ids": [node], "inbound_tags": [KNOWN_TAG]}
        stored = stored_rule(scoped.json()["id"])
        assert (stored.nodes_limited, stored.inbound_tags) == (True, [KNOWN_TAG])
        assert tags_only.json()["scope"] == {"node_ids": None, "inbound_tags": [KNOWN_TAG]}
        assert everywhere.status_code == status.HTTP_201_CREATED, everywhere.text
        assert everywhere.json()["scope"] is None
    finally:
        delete_core(access_token, core["id"])


def test_at_most_sixty_four_rules_can_exist(access_token, world):
    level = world.level()
    group = world.group()
    for _ in range(64 - rule_count()):
        world.rule(level["id"], [group])
    before = commit_revision()

    extra = post_rule(access_token, rule_body(level["id"], [group]))

    world.keep(extra)
    assert (extra.status_code, extra.json()["detail"]) == (status.HTTP_409_CONFLICT, TOO_MANY_RULES)
    assert rule_count() == 64
    assert commit_revision() == before


def test_warnings_name_a_pause_empty_groups_lost_groups_lost_servers_and_unknown_tags(access_token, world):
    level = world.level()
    empty = world.group()
    doomed = world.group()
    populated = world.group()
    world.user(doomed)
    world.user(populated)
    node = world.node()

    lonely = world.rule(level["id"], [empty])
    paused = world.rule(level["id"], [populated], enabled=False)
    orphaned = world.rule(level["id"], [doomed])
    stranded = world.rule(level["id"], [populated], scope={"node_ids": [node]})
    retagged = world.rule(level["id"], [populated])

    drop_groups([doomed])
    drop_nodes([node])
    world.node_ids.remove(node)
    asyncio.run(_retag(retagged["id"], ["an inbound that is gone"]))
    orphaned_now = get_rule(access_token, orphaned["id"]).json()
    stranded_now = get_rule(access_token, stranded["id"]).json()
    retagged_now = get_rule(access_token, retagged["id"]).json()

    assert "no_members" in _kinds(lonely)
    assert "paused" in _kinds(paused)
    assert (paused["active_now"], paused["active_applied"], paused["enabled"]) == (False, False, False)
    assert stored_rule(paused["id"]).active is False
    assert orphaned_now["groups"] == []
    assert "no_groups" in _kinds(orphaned_now)
    assert stranded_now["scope"] == {"node_ids": [], "inbound_tags": None}
    assert "no_servers" in _kinds(stranded_now)
    unknown = [warning for warning in retagged_now["warnings"] if warning["kind"] == "unknown_tags"]
    assert [warning["tags"] for warning in unknown] == [["an inbound that is gone"]]
    assert retagged_now["scope"] == {"node_ids": None, "inbound_tags": ["an inbound that is gone"]}
    assert _kinds(retagged) == set()


def test_a_group_removed_between_the_lookup_and_the_write_answers_not_found(access_token, world, monkeypatch):
    from app.fork.routers import speed_rules as rules_router

    level = world.level()
    group = world.group()
    lookups: list[str] = []
    real = rules_router._missing

    async def blind_first_lookup(db, model, ids):
        lookups.append(model.__name__)
        if len(lookups) == 1:
            return []
        return await real(db, model, ids)

    monkeypatch.setattr(rules_router, "_missing", blind_first_lookup)
    before = commit_revision()

    response = post_rule(access_token, rule_body(level["id"], [group, MISSING_ID]))

    world.keep(response)
    assert (response.status_code, response.json()["detail"]) == (
        status.HTTP_404_NOT_FOUND,
        f"Group not found: {MISSING_ID}",
    )
    assert lookups == ["Group", "Group"]
    assert commit_revision() == before
