import pytest
from fastapi import status

from app.fork.models.speed import MAX_SPEED_LEVELS
from app.fork.operation import speed_push
from tests.api import client
from tests.api.helpers import auth_headers, create_user, delete_user, unique_name
from tests.fork.speed_helpers import assign, create_level, delete_level, user_speed


@pytest.fixture
def pushed(monkeypatch):
    batches: list[list[tuple[str, int, int, int]]] = []

    def record(entries):
        batches.append([(entry.email, entry.down_bps, entry.up_bps, entry.revision) for entry in entries])

    monkeypatch.setattr(speed_push, "schedule_push", record)
    return batches


def _levels(access_token: str) -> list[dict]:
    response = client.get("/api/fork/speed-levels", headers=auth_headers(access_token))
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()["levels"]


def _post(access_token: str, body: dict):
    return client.post("/api/fork/speed-levels", headers=auth_headers(access_token), json=body)


def test_at_most_thirty_two_levels_exist(access_token):
    existing = len(_levels(access_token))
    created = []
    try:
        for _ in range(MAX_SPEED_LEVELS - existing):
            created.append(create_level(access_token, down_mbps=5))

        extra = _post(access_token, {"name": unique_name("lvl"), "down_mbps": 5})

        assert extra.status_code == status.HTTP_409_CONFLICT, extra.text
        assert len(_levels(access_token)) == MAX_SPEED_LEVELS
    finally:
        for level in created:
            delete_level(access_token, level["id"])


def test_a_duplicate_name_is_refused_whatever_its_case(access_token):
    level = create_level(access_token, name=unique_name("Dup"))
    other = create_level(access_token)
    try:
        exact = _post(access_token, {"name": level["name"], "down_mbps": 7})
        folded = _post(access_token, {"name": level["name"].upper(), "down_mbps": 7})
        renamed = client.put(
            f"/api/fork/speed-levels/{other['id']}",
            headers=auth_headers(access_token),
            json={"name": level["name"].lower(), "down_mbps": 7, "up_mbps": None},
        )

        assert exact.status_code == status.HTTP_409_CONFLICT
        assert folded.status_code == status.HTTP_409_CONFLICT
        assert renamed.status_code == status.HTTP_409_CONFLICT
    finally:
        delete_level(access_token, level["id"])
        delete_level(access_token, other["id"])


@pytest.mark.parametrize(
    "body",
    [
        {"name": "", "down_mbps": 5},
        {"name": "   ", "down_mbps": 5},
        {"name": "x" * 65, "down_mbps": 5},
        {"name": "zero", "down_mbps": 0},
        {"name": "huge", "down_mbps": 10_001},
        {"name": "zero-up", "down_mbps": 5, "up_mbps": 0},
    ],
)
def test_invalid_levels_are_refused(access_token, body):
    response = _post(access_token, body)

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


def test_a_level_without_an_upload_cap_leaves_upload_uncapped(access_token, pushed):
    level = create_level(access_token, down_mbps=12, up_mbps=None)
    user = create_user(access_token)
    try:
        listed = next(row for row in _levels(access_token) if row["id"] == level["id"])
        assert listed["up_mbps"] is None

        assign(access_token, user["username"], level["id"])

        assert pushed[-1][0][:3] == (str(user["id"]), 12_000_000, 0)
        assert user_speed(access_token, user["username"])["up_mbps"] is None
    finally:
        assign(access_token, user["username"], None)
        delete_user(access_token, user["username"])
        delete_level(access_token, level["id"])


def test_a_level_in_use_cannot_be_deleted_and_says_how_many_use_it(access_token, pushed):
    level = create_level(access_token, down_mbps=6)
    users = [create_user(access_token) for _ in range(2)]
    try:
        for user in users:
            assign(access_token, user["username"], level["id"])

        refused = client.delete(f"/api/fork/speed-levels/{level['id']}", headers=auth_headers(access_token))

        assert refused.status_code == status.HTTP_409_CONFLICT
        assert refused.json()["users_using"] == 2
        listed = next(row for row in _levels(access_token) if row["id"] == level["id"])
        assert listed["users_using"] == 2

        assign(access_token, users[0]["username"], None)
        still = client.delete(f"/api/fork/speed-levels/{level['id']}", headers=auth_headers(access_token))
        assert still.status_code == status.HTTP_409_CONFLICT
        assert still.json()["users_using"] == 1

        assign(access_token, users[1]["username"], None)
        deleted = client.delete(f"/api/fork/speed-levels/{level['id']}", headers=auth_headers(access_token))
        assert deleted.status_code == status.HTTP_200_OK, deleted.text
        assert all(row["id"] != level["id"] for row in _levels(access_token))
    finally:
        for user in users:
            assign(access_token, user["username"], None)
            delete_user(access_token, user["username"])
        delete_level(access_token, level["id"])


def test_editing_caps_restamps_only_that_levels_users_and_a_rename_restamps_nobody(access_token, pushed):
    edited_level = create_level(access_token, down_mbps=10)
    other_level = create_level(access_token, down_mbps=30)
    on_edited = create_user(access_token)
    on_other = create_user(access_token)
    try:
        before = assign(access_token, on_edited["username"], edited_level["id"]).json()["cap_revision"]
        other_before = assign(access_token, on_other["username"], other_level["id"]).json()["cap_revision"]
        pushed.clear()

        renamed = client.put(
            f"/api/fork/speed-levels/{edited_level['id']}",
            headers=auth_headers(access_token),
            json={"name": unique_name("renamed"), "down_mbps": 10, "up_mbps": None},
        )
        assert renamed.status_code == status.HTTP_200_OK, renamed.text
        assert pushed == []
        assert user_speed(access_token, on_edited["username"])["cap_revision"] == before

        raised = client.put(
            f"/api/fork/speed-levels/{edited_level['id']}",
            headers=auth_headers(access_token),
            json={"name": renamed.json()["name"], "down_mbps": 25, "up_mbps": 5},
        )
        assert raised.status_code == status.HTTP_200_OK, raised.text
        assert raised.json()["down_mbps"] == 25

        after = user_speed(access_token, on_edited["username"])
        assert after["cap_revision"] > before
        assert (after["down_mbps"], after["up_mbps"]) == (25, 5)
        assert pushed == [[(str(on_edited["id"]), 25_000_000, 5_000_000, after["cap_revision"])]]
        assert user_speed(access_token, on_other["username"])["cap_revision"] == other_before
    finally:
        for user in (on_edited, on_other):
            assign(access_token, user["username"], None)
            delete_user(access_token, user["username"])
        delete_level(access_token, edited_level["id"])
        delete_level(access_token, other_level["id"])


def test_unknown_levels_answer_not_found(access_token):
    headers = auth_headers(access_token)

    edited = client.put(
        "/api/fork/speed-levels/987654321", headers=headers, json={"name": "none", "down_mbps": 5, "up_mbps": None}
    )
    deleted = client.delete("/api/fork/speed-levels/987654321", headers=headers)

    assert edited.status_code == status.HTTP_404_NOT_FOUND
    assert deleted.status_code == status.HTTP_404_NOT_FOUND
