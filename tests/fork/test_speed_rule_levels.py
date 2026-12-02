import pytest
from fastapi import status

from app.fork.operation import speed_push
from tests.api import client
from tests.api.helpers import auth_headers, unique_name
from tests.fork.speed_helpers import assign, commit_revision
from tests.fork.speed_rule_helpers import (
    RuleWorld,
    group_caps,
    marker,
    personal_revisions,
    remove_rule,
    settle_marker,
)

ANY_NODE = 1


@pytest.fixture(autouse=True)
def pushed(monkeypatch):
    batches: list = []
    monkeypatch.setattr(speed_push, "schedule_push", batches.append)
    return batches


@pytest.fixture
def nudges(monkeypatch):
    calls: list[None] = []
    monkeypatch.setattr(speed_push, "nudge_reconcile", lambda: calls.append(None))
    return calls


@pytest.fixture
def world(access_token):
    holder = RuleWorld(access_token)
    try:
        yield holder
    finally:
        holder.close()


def _levels(access_token: str) -> dict[int, dict]:
    response = client.get("/api/fork/speed-levels", headers=auth_headers(access_token))
    assert response.status_code == status.HTTP_200_OK, response.text
    return {level["id"]: level for level in response.json()["levels"]}


def _delete_level(access_token: str, level_id: int):
    return client.delete(f"/api/fork/speed-levels/{level_id}", headers=auth_headers(access_token))


def _edit_level(access_token: str, level: dict, **caps):
    body = {"name": level["name"], "down_mbps": level["down_mbps"], "up_mbps": level["up_mbps"], **caps}
    return client.put(f"/api/fork/speed-levels/{level['id']}", headers=auth_headers(access_token), json=body)


def _sent(batches) -> list[tuple[str, int, int, int]]:
    return [
        (entry.email, entry.down_bps, entry.up_bps, entry.revision)
        for batch in batches
        for entry in (item.for_node(ANY_NODE) for item in batch)
    ]


def test_the_level_list_counts_the_rules_that_use_each_level(access_token, world):
    used = world.level()
    unused = world.level()
    group = world.group()
    member = world.user(group)
    world.rule(used["id"], [group])
    world.rule(used["id"], [group])
    assert assign(access_token, member["username"], used["id"]).status_code == status.HTTP_200_OK

    levels = _levels(access_token)

    assert (levels[used["id"]]["users_using"], levels[used["id"]]["rules_using"]) == (1, 2)
    assert (levels[unused["id"]]["users_using"], levels[unused["id"]]["rules_using"]) == (0, 0)


def test_a_level_used_by_a_rule_or_a_user_cannot_be_deleted_and_the_answer_names_both_counts(access_token, world):
    level = world.level()
    group = world.group()
    personal = world.user()
    rule = world.rule(level["id"], [group])
    assert assign(access_token, personal["username"], level["id"]).status_code == status.HTTP_200_OK

    both = _delete_level(access_token, level["id"])
    assert assign(access_token, personal["username"], None).status_code == status.HTTP_200_OK
    rules_only = _delete_level(access_token, level["id"])

    assert both.status_code == status.HTTP_409_CONFLICT, both.text
    assert (both.json()["users_using"], both.json()["rules_using"]) == (1, 1)
    assert "1 user(s)" in both.json()["detail"]
    assert "1 speed rule(s)" in both.json()["detail"]
    assert rules_only.status_code == status.HTTP_409_CONFLICT, rules_only.text
    assert (rules_only.json()["users_using"], rules_only.json()["rules_using"]) == (0, 1)
    assert level["id"] in _levels(access_token)

    assert remove_rule(access_token, rule["id"]).status_code == status.HTTP_200_OK
    deleted = _delete_level(access_token, level["id"])

    assert deleted.status_code == status.HTTP_200_OK, deleted.text
    assert level["id"] not in _levels(access_token)


def test_a_caps_edit_restamps_personal_users_and_rule_members_at_one_revision(access_token, world, pushed, nudges):
    level = world.level(down_mbps=10)
    group = world.group()
    ruled = [world.user(group) for _ in range(2)]
    personal = world.user()
    world.rule(level["id"], [group])
    assert assign(access_token, personal["username"], level["id"]).status_code == status.HTTP_200_OK
    pushed.clear()
    nudges.clear()
    settle_marker()
    before = commit_revision()

    edited = _edit_level(access_token, level, down_mbps=25, up_mbps=5)

    assert edited.status_code == status.HTTP_200_OK, edited.text
    revision = commit_revision()
    assert revision == before + 1
    assert (edited.json()["down_mbps"], edited.json()["up_mbps"], edited.json()["rules_using"]) == (25, 5, 1)
    assert personal_revisions([personal["id"]]) == {personal["id"]: revision}
    assert group_caps([user["id"] for user in ruled]) == {user["id"]: revision for user in ruled}
    assert marker() == revision
    assert _sent(pushed) == [(str(personal["id"]), 25_000_000, 5_000_000, revision)]
    assert nudges


def test_a_rename_of_a_level_a_rule_uses_restamps_nobody(access_token, world, pushed, nudges):
    level = world.level(down_mbps=10)
    group = world.group()
    member = world.user(group)
    rule = world.rule(level["id"], [group])
    pushed.clear()
    nudges.clear()
    settle_marker()
    before = commit_revision()
    raised = marker()

    renamed = _edit_level(access_token, level, name=unique_name("renamed"))

    assert renamed.status_code == status.HTTP_200_OK, renamed.text
    assert renamed.json()["rules_using"] == 1
    assert commit_revision() == before
    assert marker() == raised
    assert group_caps([member["id"]]) == {member["id"]: rule["state_revision"]}
    assert pushed == []
    assert nudges == []
