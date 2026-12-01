import pytest
from fastapi import status

from app.fork.operation import speed_push
from tests.api.helpers import create_user, delete_user
from tests.fork.speed_helpers import assign, commit_revision, create_level, delete_level, user_speed


@pytest.fixture
def pushed(monkeypatch):
    batches: list[list[tuple[str, int, int, int]]] = []

    def record(entries):
        batches.append([(entry.email, entry.down_bps, entry.up_bps, entry.revision) for entry in entries])

    monkeypatch.setattr(speed_push, "schedule_push", record)
    return batches


def test_assign_sets_the_level_and_stamps_a_fresh_revision(access_token, pushed):
    level = create_level(access_token, down_mbps=10)
    user = create_user(access_token)
    try:
        before = commit_revision()

        response = assign(access_token, user["username"], level["id"])

        assert response.status_code == status.HTTP_200_OK, response.text
        body = response.json()
        assert body["level"]["id"] == level["id"]
        assert body["down_mbps"] == 10
        assert body["up_mbps"] is None
        assert body["cap_revision"] > before
        assert user_speed(access_token, user["username"])["cap_revision"] == body["cap_revision"]
        assert pushed == [[(str(user["id"]), 10_000_000, 0, body["cap_revision"])]]
    finally:
        assign(access_token, user["username"], None)
        delete_user(access_token, user["username"])
        delete_level(access_token, level["id"])


def test_reassigning_the_same_level_changes_nothing(access_token, pushed):
    level = create_level(access_token, down_mbps=5)
    user = create_user(access_token)
    try:
        first = assign(access_token, user["username"], level["id"]).json()
        pushed.clear()

        again = assign(access_token, user["username"], level["id"])

        assert again.status_code == status.HTTP_200_OK
        assert again.json()["cap_revision"] == first["cap_revision"]
        assert pushed == []
    finally:
        assign(access_token, user["username"], None)
        delete_user(access_token, user["username"])
        delete_level(access_token, level["id"])


def test_changing_and_clearing_the_level_each_carry_a_strictly_newer_revision(access_token, pushed):
    slow = create_level(access_token, down_mbps=10)
    fast = create_level(access_token, down_mbps=20, up_mbps=4)
    user = create_user(access_token)
    email = str(user["id"])
    try:
        capped = assign(access_token, user["username"], slow["id"]).json()
        changed = assign(access_token, user["username"], fast["id"]).json()

        assert changed["level"]["id"] == fast["id"]
        assert (changed["down_mbps"], changed["up_mbps"]) == (20, 4)
        assert changed["cap_revision"] > capped["cap_revision"]

        cleared = assign(access_token, user["username"], None)

        assert cleared.status_code == status.HTTP_200_OK
        body = cleared.json()
        assert body["level"] is None
        assert body["down_mbps"] is None
        assert body["up_mbps"] is None
        clear_entry = pushed[-1]
        assert len(clear_entry) == 1
        assert clear_entry[0][:3] == (email, 0, 0)
        assert clear_entry[0][3] > changed["cap_revision"]
        assert commit_revision() >= clear_entry[0][3]
        assert pushed[1] == [(email, 20_000_000, 4_000_000, changed["cap_revision"])]

        pushed.clear()
        again = assign(access_token, user["username"], None)
        assert again.status_code == status.HTTP_200_OK
        assert pushed == []
        assert user_speed(access_token, user["username"])["level"] is None
    finally:
        assign(access_token, user["username"], None)
        delete_user(access_token, user["username"])
        delete_level(access_token, slow["id"])
        delete_level(access_token, fast["id"])


def test_revisions_are_strictly_monotonic_across_users(access_token, pushed):
    level = create_level(access_token, down_mbps=8)
    first_user = create_user(access_token)
    second_user = create_user(access_token)
    try:
        first = assign(access_token, first_user["username"], level["id"]).json()
        second = assign(access_token, second_user["username"], level["id"]).json()

        assert second["cap_revision"] > first["cap_revision"]
    finally:
        for user in (first_user, second_user):
            assign(access_token, user["username"], None)
            delete_user(access_token, user["username"])
        delete_level(access_token, level["id"])


def test_unknown_level_or_user_is_refused(access_token, pushed):
    user = create_user(access_token)
    try:
        missing_level = assign(access_token, user["username"], 987_654_321)
        missing_user = assign(access_token, "no_such_user_for_speed", None)

        assert missing_level.status_code == status.HTTP_404_NOT_FOUND
        assert missing_user.status_code == status.HTTP_404_NOT_FOUND
        assert user_speed(access_token, user["username"])["level"] is None
        assert pushed == []
    finally:
        delete_user(access_token, user["username"])


def test_a_user_without_a_level_is_unlimited(access_token, pushed):
    user = create_user(access_token)
    try:
        body = user_speed(access_token, user["username"])

        assert body["level"] is None
        assert body["down_mbps"] is None
        assert body["up_mbps"] is None
        assert body["per_node"] == []
    finally:
        delete_user(access_token, user["username"])
