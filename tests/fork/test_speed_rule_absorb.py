import asyncio
from datetime import UTC, datetime

import pytest
from fastapi import status

from app.fork.operation import speed_push
from app.node import node_manager, sync as node_sync
from tests.api import GetTestDB, client, engine as test_engine
from tests.api.helpers import auth_headers
from tests.fork.speed_helpers import SpeedNode, assign, commit_revision, use_contract_messages, use_speed_db
from tests.fork.speed_rule_helpers import (
    ABSORB_DENIED,
    GROUPS_DENIED,
    MISSING_ID,
    RULE_NOT_FOUND,
    LimitedAdmin,
    RuleWorld,
    absorb,
    group_caps,
    marker,
    members,
    personal_revisions,
    settle_marker,
)

WEDNESDAY_NOON = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
ABSORBER = {
    "nodes": {"update": True},
    "groups": {"read": True},
    "users": {"read": {"scope": 2}, "update": {"scope": 2}},
}
OWN_USERS = {
    "nodes": {"update": True},
    "groups": {"read": True},
    "users": {"read": {"scope": 1}, "update": {"scope": 1}},
}
NO_GROUP_READ = {"nodes": {"update": True}, "users": {"read": {"scope": 2}, "update": {"scope": 2}}}
READ_ONLY_USERS = {"nodes": {"update": True}, "groups": {"read": True}, "users": {"read": {"scope": 2}}}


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


@pytest.fixture
def ruled(access_token, world):
    level = world.level(down_mbps=20)
    other = world.level(down_mbps=35)
    group = world.group()
    matching = [world.user(group) for _ in range(2)]
    differing = world.user(group)
    plain = world.user(group)
    for user in matching:
        assert assign(access_token, user["username"], level["id"]).status_code == status.HTTP_200_OK
    assert assign(access_token, differing["username"], other["id"]).status_code == status.HTTP_200_OK
    return {
        "level": level,
        "group": group,
        "matching": matching,
        "differing": differing,
        "plain": plain,
    }


@pytest.fixture
def speed_node(monkeypatch, world):
    use_contract_messages(monkeypatch)
    use_speed_db(monkeypatch, GetTestDB, test_engine)
    monkeypatch.setattr(speed_push, "_state", speed_push.DeliveryState())

    async def quiet(*args, **kwargs):
        return None

    monkeypatch.setattr(node_sync, "_dispatch_user_update", quiet)
    monkeypatch.setattr(node_sync, "_dispatch_users_update", quiet)
    node_id = world.node()
    node = SpeedNode()
    monkeypatch.setattr(node_manager, "_nodes", {node_id: node})
    return node_id, node


def _round() -> None:
    asyncio.run(speed_push.run_speed_reconcile())


def test_a_dry_run_counts_matching_and_differing_members_and_writes_nothing(access_token, world, ruled):
    rule = world.rule(ruled["level"]["id"], [ruled["group"]])
    settle_marker()
    before = commit_revision()
    raised = marker()
    personal = personal_revisions([user["id"] for user in [*ruled["matching"], ruled["differing"]]])

    preview = absorb(access_token, rule["id"], True)

    assert preview.status_code == status.HTTP_200_OK, preview.text
    assert preview.json() == {
        "matching": 2,
        "differing": 1,
        "rule_active_now": True,
        "uncapped_until_window_opens": False,
        "moved": 0,
    }
    assert commit_revision() == before
    assert marker() == raised
    assert personal_revisions(personal) == personal


def test_the_real_run_moves_matching_members_in_one_step_and_the_node_keeps_the_same_caps(
    access_token, world, ruled, speed_node
):
    node_id, node = speed_node
    rule = world.rule(ruled["level"]["id"], [ruled["group"]])
    moved_ids = [user["id"] for user in ruled["matching"]]
    emails = [str(user_id) for user_id in moved_ids]
    differing_revision = personal_revisions([ruled["differing"]["id"]])
    _round()
    enforced = {email: node.model.enforcing(email) for email in emails}
    assert enforced == {email: (20_000_000, 0, ()) for email in emails}
    held = {email: node.model.caps[email][2] for email in emails}
    settle_marker()
    before = commit_revision()
    node.requests.clear()

    applied = absorb(access_token, rule["id"], False)

    assert applied.status_code == status.HTTP_200_OK, applied.text
    assert applied.json() == {
        "matching": 2,
        "differing": 1,
        "rule_active_now": True,
        "uncapped_until_window_opens": False,
        "moved": 2,
    }
    revision = commit_revision()
    assert revision == before + 1
    assert personal_revisions(moved_ids) == {}
    assert group_caps(moved_ids) == {user_id: revision for user_id in moved_ids}
    assert personal_revisions([ruled["differing"]["id"]]) == differing_revision
    assert ruled["differing"]["id"] not in group_caps([ruled["differing"]["id"]])
    assert members(rule["id"]) >= {*moved_ids, ruled["differing"]["id"]}
    assert marker() == revision

    _round()

    assert {email: node.model.enforcing(email) for email in emails} == enforced
    assert all(node.model.caps[email][2] >= revision > held[email] for email in emails)
    assert len(node.requests) == 1
    assert node.requests[0][1] is True
    assert node_id in speed_push._state.snapshot_revision


def test_absorbing_into_a_rule_outside_its_window_warns_that_members_go_uncapped_until_it_opens(
    access_token, world, ruled, monkeypatch
):
    monkeypatch.setattr("app.fork.routers.speed_rules.panel_clock", lambda: WEDNESDAY_NOON)
    rule = world.rule(
        ruled["level"]["id"],
        [ruled["group"]],
        schedule={"mode": "window", "start": "20:00", "end": "22:00", "timezone": "UTC"},
    )

    preview = absorb(access_token, rule["id"], True)

    assert preview.status_code == status.HTTP_200_OK, preview.text
    assert (preview.json()["rule_active_now"], preview.json()["uncapped_until_window_opens"]) == (False, True)
    assert (preview.json()["matching"], preview.json()["moved"]) == (2, 0)


def test_absorb_needs_users_update_for_all_users_and_no_group_limit(access_token, world, ruled):
    rule = world.rule(ruled["level"]["id"], [ruled["group"]])
    own = LimitedAdmin(access_token, OWN_USERS)
    readers = LimitedAdmin(access_token, READ_ONLY_USERS)
    limited = LimitedAdmin(access_token, ABSORBER, [ruled["group"]])
    blind = LimitedAdmin(access_token, NO_GROUP_READ)
    allowed = LimitedAdmin(access_token, ABSORBER)
    try:
        refused = [
            absorb(admin.token, rule_id, dry_run)
            for admin in (own, readers, limited)
            for rule_id in (rule["id"], MISSING_ID)
            for dry_run in (True, False)
        ]
        groupless = [absorb(blind.token, rule_id, True) for rule_id in (rule["id"], MISSING_ID)]
        preview = absorb(allowed.token, rule["id"], True)
        missing = absorb(allowed.token, MISSING_ID, True)

        assert [answer.status_code for answer in refused] == [status.HTTP_403_FORBIDDEN] * len(refused)
        assert {answer.json()["detail"] for answer in refused} == {ABSORB_DENIED}
        assert [answer.status_code for answer in groupless] == [status.HTTP_403_FORBIDDEN] * 2
        assert {answer.json()["detail"] for answer in groupless} == {GROUPS_DENIED}
        assert preview.status_code == status.HTTP_200_OK, preview.text
        assert (missing.status_code, missing.json()["detail"]) == (status.HTTP_404_NOT_FOUND, RULE_NOT_FOUND)
        assert len(personal_revisions([user["id"] for user in ruled["matching"]])) == 2
    finally:
        for admin in (own, readers, limited, blind, allowed):
            admin.close()


@pytest.mark.parametrize(
    "body", [{}, {"dry_run": "yes"}, {"dry_run": True, "users": []}], ids=["empty", "text", "extra"]
)
def test_an_absorb_request_must_say_plainly_whether_it_is_a_dry_run(access_token, world, ruled, body):
    rule = world.rule(ruled["level"]["id"], [ruled["group"]])
    before = commit_revision()

    response = client.post(f"/api/fork/speed-rules/{rule['id']}/absorb", headers=auth_headers(access_token), json=body)

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, response.text
    assert commit_revision() == before
    assert len(personal_revisions([user["id"] for user in ruled["matching"]])) == 2
