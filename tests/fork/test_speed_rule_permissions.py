import pytest
from fastapi import status

from app.fork.operation import speed_push
from tests.fork.speed_rule_helpers import (
    GROUP_OUTSIDE_ACCESS,
    GROUPS_DENIED,
    LIST_DENIED,
    MISSING_ID,
    RULE_NOT_FOUND,
    LimitedAdmin,
    RuleWorld,
    absorb,
    get_rule,
    list_rules,
    listed,
    members,
    post_rule,
    put_rule,
    remove_rule,
    rule_body,
    rule_groups,
    stored_rule,
)

KNOWN_TAG = "VMess TCP"
UNKNOWN_TAG = "no such entry point to probe"
NODE_UPDATE_DENIED = "Permission denied: nodes.update"
LIST_BY_NODES = {"nodes": {"read": True}}
LIST_BY_USERS = {"users": {"read": {"scope": 1}}}
UNRELATED = {"hosts": {"read": True}}
NO_GROUP_READ = {"nodes": {"update": True, "read": True}}
NO_NODE_UPDATE = {"nodes": {"read": True}, "groups": {"read": True}}
WRITER = {"nodes": {"update": True, "read": True}, "groups": {"read_simple": True}}
WRITER_WITHOUT_NODE_READ = {"nodes": {"update": True}, "groups": {"read": True}, "hosts": {"read": True}}
WRITER_WITHOUT_HOSTS = {"nodes": {"update": True, "read_simple": True}, "groups": {"read": True}}
WRITER_WITH_PICKERS = {
    "nodes": {"update": True, "read_simple": True},
    "groups": {"read": True},
    "hosts": {"read": True},
}


@pytest.fixture(autouse=True)
def no_push(monkeypatch):
    monkeypatch.setattr(speed_push, "schedule_push", lambda entries: None)


@pytest.fixture
def world(access_token):
    holder = RuleWorld(access_token)
    try:
        yield holder
    finally:
        holder.close()


def _same_refusal(answers, code: int, detail: str) -> None:
    assert [answer.status_code for answer in answers] == [code] * len(answers), [answer.text for answer in answers]
    assert {answer.json()["detail"] for answer in answers} == {detail}


def _unchanged(rule: dict) -> None:
    stored = stored_rule(rule["id"])
    assert stored is not None
    assert (stored.name, stored.level_id) == (rule["name"], rule["level"]["id"])
    assert rule_groups(rule["id"]) == {group["id"] for group in rule["groups"]}


@pytest.mark.parametrize("permissions", [LIST_BY_NODES, LIST_BY_USERS], ids=["nodes.read", "users.read"])
def test_a_node_or_user_reader_lists_and_reads_rules_but_cannot_change_them(access_token, world, permissions):
    level = world.level()
    group = world.group()
    rule = world.rule(level["id"], [group])
    admin = LimitedAdmin(access_token, permissions)
    try:
        shown = listed(admin.token)
        fetched = get_rule(admin.token, rule["id"])
        changes = [
            post_rule(admin.token, rule_body(level["id"], [group])),
            put_rule(admin.token, rule["id"], rule_body(level["id"], [group])),
            remove_rule(admin.token, rule["id"]),
            absorb(admin.token, rule["id"], True),
        ]

        assert rule["id"] in shown
        assert fetched.status_code == status.HTTP_200_OK, fetched.text
        assert [answer.status_code for answer in changes] == [status.HTTP_403_FORBIDDEN] * 4
        _unchanged(rule)
    finally:
        admin.close()


def test_listing_rules_needs_a_node_or_user_read_scope(access_token, world):
    level = world.level()
    group = world.group()
    rule = world.rule(level["id"], [group])
    admin = LimitedAdmin(access_token, UNRELATED)
    try:
        answers = [list_rules(admin.token), get_rule(admin.token, rule["id"]), get_rule(admin.token, MISSING_ID)]

        _same_refusal(answers, status.HTTP_403_FORBIDDEN, LIST_DENIED)
    finally:
        admin.close()


@pytest.mark.parametrize(
    ("permissions", "detail"),
    [(NO_GROUP_READ, GROUPS_DENIED), (NO_NODE_UPDATE, NODE_UPDATE_DENIED)],
    ids=["without groups read", "without nodes.update"],
)
def test_changing_rules_is_refused_alike_for_existing_and_missing_ids(access_token, world, permissions, detail):
    level = world.level()
    group = world.group()
    rule = world.rule(level["id"], [group])
    admin = LimitedAdmin(access_token, permissions)
    try:
        answers = [
            post_rule(admin.token, rule_body(level["id"], [group])),
            post_rule(admin.token, rule_body(MISSING_ID, [MISSING_ID])),
            put_rule(admin.token, rule["id"], rule_body(level["id"], [group])),
            put_rule(admin.token, MISSING_ID, rule_body(level["id"], [group])),
            remove_rule(admin.token, rule["id"]),
            remove_rule(admin.token, MISSING_ID),
            absorb(admin.token, rule["id"], True),
            absorb(admin.token, MISSING_ID, True),
        ]

        for answer in answers:
            world.keep(answer)
        _same_refusal(answers, status.HTTP_403_FORBIDDEN, detail)
        assert all(str(MISSING_ID) not in answer.text for answer in answers)
        _unchanged(rule)
    finally:
        admin.close()


@pytest.mark.parametrize("groups", [{"read_simple": True}, {"read": True}], ids=["groups.read_simple", "groups.read"])
def test_node_settings_with_a_group_read_scope_create_edit_and_delete_rules(access_token, world, groups):
    level = world.level()
    group = world.group()
    world.user(group)
    admin = LimitedAdmin(access_token, {"nodes": {"update": True}, "groups": groups})
    try:
        created = post_rule(admin.token, rule_body(level["id"], [group]))
        world.keep(created)
        assert created.status_code == status.HTTP_201_CREATED, created.text
        rule_id = created.json()["id"]
        renamed = rule_body(level["id"], [group])

        edited = put_rule(admin.token, rule_id, renamed)
        deleted = remove_rule(admin.token, rule_id)

        assert edited.status_code == status.HTTP_200_OK, edited.text
        assert edited.json()["name"] == renamed["name"]
        assert (deleted.status_code, deleted.json()) == (status.HTTP_200_OK, {"id": rule_id})
        assert stored_rule(rule_id) is None
        assert members(rule_id) == set()
    finally:
        admin.close()


def test_a_server_scope_without_a_node_read_scope_is_refused_alike_for_existing_and_missing_nodes(access_token, world):
    level = world.level()
    group = world.group()
    node = world.node()
    rule = world.rule(level["id"], [group])
    admin = LimitedAdmin(access_token, WRITER_WITHOUT_NODE_READ)
    try:
        answers = [
            post_rule(admin.token, rule_body(level["id"], [group], scope={"node_ids": [node]})),
            post_rule(admin.token, rule_body(level["id"], [group], scope={"node_ids": [MISSING_ID]})),
            put_rule(admin.token, rule["id"], rule_body(level["id"], [group], scope={"node_ids": [node]})),
            put_rule(admin.token, MISSING_ID, rule_body(level["id"], [group], scope={"node_ids": [MISSING_ID]})),
        ]

        for answer in answers:
            world.keep(answer)
        assert [answer.status_code for answer in answers] == [status.HTTP_403_FORBIDDEN] * 4
        assert len({answer.text for answer in answers}) == 1
        assert str(node) not in answers[0].text
        assert str(MISSING_ID) not in answers[1].text
        _unchanged(rule)
    finally:
        admin.close()


def test_a_config_scope_without_hosts_read_is_refused_alike_for_known_and_unknown_tags(access_token, world):
    level = world.level()
    group = world.group()
    admin = LimitedAdmin(access_token, WRITER_WITHOUT_HOSTS)
    try:
        answers = [
            post_rule(admin.token, rule_body(level["id"], [group], scope={"inbound_tags": [KNOWN_TAG]})),
            post_rule(admin.token, rule_body(level["id"], [group], scope={"inbound_tags": [UNKNOWN_TAG]})),
            post_rule(
                admin.token,
                rule_body(level["id"], [group], scope={"node_ids": [MISSING_ID], "inbound_tags": [KNOWN_TAG]}),
            ),
        ]

        for answer in answers:
            world.keep(answer)
        assert [answer.status_code for answer in answers] == [status.HTTP_403_FORBIDDEN] * 3
        assert len({answer.text for answer in answers}) == 1
        assert KNOWN_TAG not in answers[0].text
        assert UNKNOWN_TAG not in answers[1].text
        assert str(MISSING_ID) not in answers[2].text
    finally:
        admin.close()


def test_an_admin_who_may_pick_servers_and_configs_gets_the_lookup_answers(access_token, world):
    level = world.level()
    group = world.group()
    admin = LimitedAdmin(access_token, WRITER_WITH_PICKERS)
    try:
        missing = post_rule(admin.token, rule_body(level["id"], [group], scope={"node_ids": [MISSING_ID]}))
        unknown = post_rule(admin.token, rule_body(level["id"], [group], scope={"inbound_tags": [UNKNOWN_TAG]}))

        for answer in (missing, unknown):
            world.keep(answer)
        assert (missing.status_code, missing.json()["detail"]) == (
            status.HTTP_404_NOT_FOUND,
            f"Node not found: {MISSING_ID}",
        )
        assert (unknown.status_code, unknown.json()["detail"]) == (
            status.HTTP_400_BAD_REQUEST,
            f"Unknown inbound tag: {UNKNOWN_TAG}",
        )
    finally:
        admin.close()


def test_a_group_restricted_admin_naming_another_group_is_refused_before_any_lookup(access_token, world):
    level = world.level()
    mine = world.group()
    theirs = world.group()
    admin = LimitedAdmin(access_token, WRITER, [mine])
    try:
        answers = [
            post_rule(admin.token, rule_body(level["id"], [theirs])),
            post_rule(admin.token, rule_body(level["id"], [MISSING_ID])),
            post_rule(admin.token, rule_body(level["id"], [mine, theirs])),
            post_rule(admin.token, rule_body(MISSING_ID, [theirs])),
            post_rule(admin.token, rule_body(level["id"], [theirs], scope={"node_ids": [MISSING_ID]})),
        ]
        allowed = post_rule(admin.token, rule_body(level["id"], [mine]))

        for answer in [*answers, allowed]:
            world.keep(answer)
        _same_refusal(answers, status.HTTP_403_FORBIDDEN, GROUP_OUTSIDE_ACCESS)
        assert all(str(theirs) not in answer.text and str(MISSING_ID) not in answer.text for answer in answers)
        assert allowed.status_code == status.HTTP_201_CREATED, allowed.text
    finally:
        admin.close()


def test_a_group_restricted_admin_sees_and_changes_only_rules_whose_groups_are_all_its_own(access_token, world):
    level = world.level()
    mine = world.group()
    theirs = world.group()
    inside = world.rule(level["id"], [mine])
    outside = world.rule(level["id"], [theirs])
    mixed = world.rule(level["id"], [mine, theirs])
    admin = LimitedAdmin(access_token, WRITER, [mine])
    try:
        shown = listed(admin.token)
        hidden = [
            get_rule(admin.token, outside["id"]),
            get_rule(admin.token, mixed["id"]),
            get_rule(admin.token, MISSING_ID),
            put_rule(admin.token, outside["id"], rule_body(level["id"], [mine])),
            put_rule(admin.token, mixed["id"], rule_body(level["id"], [mine])),
            put_rule(admin.token, MISSING_ID, rule_body(level["id"], [mine])),
            remove_rule(admin.token, outside["id"]),
            remove_rule(admin.token, mixed["id"]),
            remove_rule(admin.token, MISSING_ID),
        ]

        assert inside["id"] in shown
        assert outside["id"] not in shown
        assert mixed["id"] not in shown
        _same_refusal(hidden, status.HTTP_404_NOT_FOUND, RULE_NOT_FOUND)
        _unchanged(outside)
        _unchanged(mixed)

        edited = put_rule(admin.token, inside["id"], rule_body(level["id"], [mine]))
        deleted = remove_rule(admin.token, inside["id"])

        assert edited.status_code == status.HTTP_200_OK, edited.text
        assert deleted.status_code == status.HTTP_200_OK, deleted.text
        assert stored_rule(inside["id"]) is None
    finally:
        admin.close()


def test_group_names_stay_hidden_without_a_group_read_scope(access_token, world):
    level = world.level()
    group = world.group()
    rule = world.rule(level["id"], [group])
    blind = LimitedAdmin(access_token, LIST_BY_NODES)
    sighted = LimitedAdmin(access_token, {"nodes": {"read": True}, "groups": {"read_simple": True}})
    try:
        unnamed = [{"id": group, "name": None}]

        assert listed(blind.token)[rule["id"]]["groups"] == unnamed
        assert get_rule(blind.token, rule["id"]).json()["groups"] == unnamed
        assert world.group_names[group] not in list_rules(blind.token).text
        assert listed(sighted.token)[rule["id"]]["groups"] == [{"id": group, "name": world.group_names[group]}]
    finally:
        blind.close()
        sighted.close()


def test_an_overlap_with_a_rule_the_admin_cannot_see_is_reported_without_naming_it(access_token, world):
    wide = world.level(down_mbps=50)
    narrow = world.level(down_mbps=20)
    mine = world.group()
    theirs = world.group()
    world.user(mine, theirs)
    visible = world.rule(wide["id"], [mine])
    hidden = world.rule(narrow["id"], [theirs])
    anonymous = {"kind": "overlaps", "rule_id": None, "node_ids": None, "tags": None}
    admin = LimitedAdmin(access_token, WRITER, [mine])
    try:
        owner_view = listed(access_token)[visible["id"]]
        answers = [
            listed(admin.token)[visible["id"]],
            get_rule(admin.token, visible["id"]).json(),
            put_rule(admin.token, visible["id"], rule_body(wide["id"], [mine], name=visible["name"])).json(),
        ]

        assert {"kind": "overlaps", "rule_id": hidden["id"], "node_ids": None, "tags": None} in owner_view["warnings"]
        for answer in answers:
            assert hidden["id"] not in {warning["rule_id"] for warning in answer["warnings"]}
            assert anonymous in answer["warnings"]
    finally:
        admin.close()
