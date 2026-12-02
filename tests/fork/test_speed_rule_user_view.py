import pytest
from fastapi import status

from app.fork.operation import speed_push
from tests.api import client
from tests.api.helpers import auth_headers, create_core, delete_core
from tests.fork.speed_helpers import assign
from tests.fork.speed_rule_helpers import LimitedAdmin, RuleWorld, listed

FIRST_TAG = "VMess TCP"
SECOND_TAG = "VMess Websocket"
USERS_ONLY = {"users": {"read": {"scope": 2}}}
USERS_AND_NODE_NAMES = {"users": {"read": {"scope": 2}}, "nodes": {"read_simple": True}}
USERS_AND_NODES = {"users": {"read": {"scope": 2}}, "nodes": {"read": True}}
STATE_FIELDS = ("state", "uncapped_backends", "effective", "from_rules", "warnings")


@pytest.fixture(autouse=True)
def no_push(monkeypatch):
    monkeypatch.setattr(speed_push, "schedule_push", lambda entries: None)


@pytest.fixture
def world(access_token):
    holder = RuleWorld(access_token)
    core = create_core(access_token)
    try:
        yield holder
    finally:
        holder.close()
        delete_core(access_token, core["id"])


def _view(token: str, username: str) -> dict:
    response = client.get(f"/api/fork/users/{username}/speed", headers=auth_headers(token))
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()


def _rows(view: dict, node_ids) -> dict[int, dict]:
    return {row["node_id"]: row for row in view["per_node"] if row["node_id"] in node_ids}


def _overlaps(rule: dict) -> dict[int, list[int] | None]:
    return {warning["rule_id"]: warning["node_ids"] for warning in rule["warnings"] if warning["kind"] == "overlaps"}


def test_a_group_member_sees_its_rules_and_the_lowest_values_on_the_union_per_node(access_token, world):
    first_node, second_node, idle_node = world.node(), world.node(), world.node()
    wide = world.level(down_mbps=50)
    narrow = world.level(down_mbps=20, up_mbps=5)
    group = world.group()
    member = world.user(group)
    broad = world.rule(wide["id"], [group], scope={"node_ids": [first_node, second_node], "inbound_tags": [FIRST_TAG]})
    strict = world.rule(narrow["id"], [group], scope={"node_ids": [second_node], "inbound_tags": [SECOND_TAG]})
    paused = world.rule(narrow["id"], [group], scope={"node_ids": [idle_node]}, enabled=False)

    view = _view(access_token, member["username"])

    assert view["source"] == "group"
    assert view["level"] is None
    assert {rule["id"]: rule for rule in view["rules"]} == {
        broad["id"]: {
            "id": broad["id"],
            "name": broad["name"],
            "active_now": True,
            "active_applied": True,
            "next_change_at": None,
            "overridden": False,
        },
        strict["id"]: {
            "id": strict["id"],
            "name": strict["name"],
            "active_now": True,
            "active_applied": True,
            "next_change_at": None,
            "overridden": False,
        },
        paused["id"]: {
            "id": paused["id"],
            "name": paused["name"],
            "active_now": False,
            "active_applied": False,
            "next_change_at": None,
            "overridden": False,
        },
    }
    rows = _rows(view, [first_node, second_node, idle_node])
    assert set(rows) == {first_node, second_node, idle_node}
    assert rows[first_node]["effective"] == {"down_mbps": 50, "up_mbps": None, "inbound_tags": [FIRST_TAG]}
    assert rows[first_node]["from_rules"] == [broad["id"]]
    assert rows[first_node]["warnings"] == []
    assert rows[second_node]["effective"] == {
        "down_mbps": 20,
        "up_mbps": 5,
        "inbound_tags": sorted([FIRST_TAG, SECOND_TAG]),
    }
    assert rows[second_node]["from_rules"] == sorted([broad["id"], strict["id"]])
    assert sorted(rows[second_node]["warnings"]) == ["shared", "stricter"]
    assert rows[idle_node]["effective"] is None
    assert rows[idle_node]["from_rules"] == []
    assert rows[idle_node]["state"] == "applied"


def test_a_rule_on_every_inbound_absorbs_the_named_ones(access_token, world):
    node = world.node()
    named = world.level(down_mbps=50)
    everywhere = world.level(down_mbps=40)
    group = world.group()
    member = world.user(group)
    world.rule(named["id"], [group], scope={"node_ids": [node], "inbound_tags": [FIRST_TAG]})
    world.rule(everywhere["id"], [group], scope={"node_ids": [node]})

    row = _rows(_view(access_token, member["username"]), [node])[node]

    assert row["effective"] == {"down_mbps": 40, "up_mbps": None, "inbound_tags": []}
    assert row["warnings"] == ["shared"]


def test_a_personal_level_overrides_every_rule_and_says_so(access_token, world):
    node = world.node()
    ruled = world.level(down_mbps=50)
    personal = world.level(down_mbps=7)
    group = world.group()
    member = world.user(group)
    rule = world.rule(ruled["id"], [group], scope={"node_ids": [node]})
    assert assign(access_token, member["username"], personal["id"]).status_code == status.HTTP_200_OK

    view = _view(access_token, member["username"])

    assert view["source"] == "personal"
    assert view["level"]["id"] == personal["id"]
    assert [(entry["id"], entry["overridden"]) for entry in view["rules"]] == [(rule["id"], True)]
    row = _rows(view, [node])[node]
    assert row["effective"] == {"down_mbps": 7, "up_mbps": None, "inbound_tags": []}
    assert row["from_rules"] == []
    assert row["warnings"] == []


def test_a_user_with_neither_a_level_nor_a_rule_has_no_source(access_token, world):
    loner = world.user()

    view = _view(access_token, loner["username"])

    assert (view["source"], view["rules"], view["per_node"], view["level"]) == ("none", [], [], None)


@pytest.mark.parametrize(
    ("permissions", "names", "states"),
    [(USERS_ONLY, False, False), (USERS_AND_NODE_NAMES, True, False), (USERS_AND_NODES, True, True)],
    ids=["users.read", "nodes.read_simple", "nodes.read"],
)
def test_the_new_node_fields_follow_the_node_visibility_rules(access_token, world, permissions, names, states):
    node = world.node()
    level = world.level(down_mbps=30)
    group = world.group()
    member = world.user(group)
    rule = world.rule(level["id"], [group], scope={"node_ids": [node]})
    admin = LimitedAdmin(access_token, permissions)
    try:
        view = _view(admin.token, member["username"])

        assert view["source"] == "group"
        assert [entry["id"] for entry in view["rules"]] == [rule["id"]]
        row = _rows(view, [node])[node]
        assert (row["node_name"] is not None) is names
        assert all((row[field] is not None) is states for field in STATE_FIELDS), row
        if states:
            assert row["effective"] == {"down_mbps": 30, "up_mbps": None, "inbound_tags": []}
            assert row["from_rules"] == [rule["id"]]
    finally:
        admin.close()


def test_two_rules_that_share_a_member_and_a_server_with_different_caps_warn_of_an_overlap(access_token, world):
    node = world.node()
    fast = world.level(down_mbps=50)
    slow = world.level(down_mbps=20)
    left = world.group()
    right = world.group()
    apart = world.group()
    world.user(left, right)
    world.user(apart)
    near = world.rule(fast["id"], [left], scope={"node_ids": [node]})
    wide = world.rule(slow["id"], [right])
    twin = world.rule(fast["id"], [left], scope={"node_ids": [node]})
    distant = world.rule(slow["id"], [apart])

    rules = listed(access_token)

    assert _overlaps(rules[near["id"]]) == {wide["id"]: [node]}
    assert _overlaps(rules[twin["id"]]) == {wide["id"]: [node]}
    assert _overlaps(rules[wide["id"]]) == {near["id"]: [node], twin["id"]: [node]}
    assert _overlaps(rules[distant["id"]]) == {}


def test_a_group_restricted_admin_sees_only_the_rules_it_may_manage_in_a_user_view(access_token, world):
    node = world.node()
    own_group, other_group = world.group(), world.group()
    member = world.user(own_group, other_group)
    own = world.rule(world.level(down_mbps=40)["id"], [own_group], scope={"node_ids": [node]})
    other = world.rule(world.level(down_mbps=15)["id"], [other_group], scope={"node_ids": [node]})
    admin = LimitedAdmin(access_token, USERS_AND_NODES, allowed_group_ids=[own_group])
    try:
        view = _view(admin.token, member["username"])
    finally:
        admin.close()

    assert [entry["id"] for entry in view["rules"]] == [own["id"]]
    row = _rows(view, [node])[node]
    assert row["from_rules"] == [own["id"]]
    assert row["effective"]["down_mbps"] == 15
    full = _view(access_token, member["username"])
    assert sorted(entry["id"] for entry in full["rules"]) == sorted([own["id"], other["id"]])
