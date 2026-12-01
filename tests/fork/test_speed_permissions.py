import pytest
from fastapi import status

from app.fork.operation import speed_push
from tests.api import client
from tests.api.helpers import auth_headers, create_user, delete_user, unique_name
from tests.api.scoped_admin import ScopedAdmin
from tests.fork.speed_helpers import assign, create_level, delete_level

NODE_SETTINGS = {"nodes": {"read": True, "update": True}}
EDIT_EVERY_USER = {"users": {"read": {"scope": 2}, "update": {"scope": 2}}}
EDIT_OWN_USERS = {"users": {"create": True, "read": {"scope": 1}, "update": {"scope": 1}}}


@pytest.fixture(autouse=True)
def no_push(monkeypatch):
    monkeypatch.setattr(speed_push, "schedule_push", lambda entries: None)


READ_OWN_USERS = {"users": {"read": {"scope": 1}}}
UNRELATED = {"groups": {"read": True}}


def _level_changes_are_refused(headers: dict, level: dict) -> None:
    body = {"name": unique_name("lvl"), "down_mbps": 5, "up_mbps": None}
    assert client.post("/api/fork/speed-levels", headers=headers, json=body).status_code == 403
    assert client.put(f"/api/fork/speed-levels/{level['id']}", headers=headers, json=body).status_code == 403
    assert client.delete(f"/api/fork/speed-levels/{level['id']}", headers=headers).status_code == 403


@pytest.mark.parametrize("permissions", [EDIT_EVERY_USER, READ_OWN_USERS], ids=["user-edit", "user-read"])
def test_a_user_reader_sees_the_levels_but_changing_them_needs_the_node_settings_scope(access_token, permissions):
    level = create_level(access_token)
    admin = ScopedAdmin(access_token, permissions)
    try:
        headers = auth_headers(admin.token)

        listed = client.get("/api/fork/speed-levels", headers=headers)

        assert listed.status_code == status.HTTP_200_OK, listed.text
        assert level["id"] in {row["id"] for row in listed.json()["levels"]}
        _level_changes_are_refused(headers, level)
    finally:
        admin.close()
        delete_level(access_token, level["id"])


def test_listing_levels_needs_a_node_or_user_read_scope(access_token):
    level = create_level(access_token)
    admin = ScopedAdmin(access_token, UNRELATED)
    try:
        headers = auth_headers(admin.token)

        assert client.get("/api/fork/speed-levels", headers=headers).status_code == status.HTTP_403_FORBIDDEN
        _level_changes_are_refused(headers, level)
    finally:
        admin.close()
        delete_level(access_token, level["id"])


def test_assigning_needs_the_user_edit_scope(access_token):
    level = create_level(access_token)
    user = create_user(access_token)
    node_admin = ScopedAdmin(access_token, NODE_SETTINGS)
    user_admin = ScopedAdmin(access_token, EDIT_EVERY_USER)
    try:
        refused = assign(node_admin.token, user["username"], level["id"])
        unread = client.get(f"/api/fork/users/{user['username']}/speed", headers=auth_headers(node_admin.token))
        created = client.post(
            "/api/fork/speed-levels",
            headers=auth_headers(node_admin.token),
            json={"name": unique_name("lvl"), "down_mbps": 5, "up_mbps": None},
        )

        assert refused.status_code == status.HTTP_403_FORBIDDEN
        assert unread.status_code == status.HTTP_403_FORBIDDEN
        assert created.status_code == status.HTTP_201_CREATED
        delete_level(access_token, created.json()["id"])

        allowed = assign(user_admin.token, user["username"], level["id"])
        read = client.get(f"/api/fork/users/{user['username']}/speed", headers=auth_headers(user_admin.token))

        assert allowed.status_code == status.HTTP_200_OK, allowed.text
        assert read.status_code == status.HTTP_200_OK
        assert read.json()["level"]["id"] == level["id"]
    finally:
        node_admin.close()
        user_admin.close()
        assign(access_token, user["username"], None)
        delete_user(access_token, user["username"])
        delete_level(access_token, level["id"])


def test_an_admin_limited_to_own_users_cannot_cap_someone_elses(access_token):
    level = create_level(access_token)
    stranger = create_user(access_token)
    admin = ScopedAdmin(access_token, EDIT_OWN_USERS)
    own = create_user(admin.token)
    try:
        refused = assign(admin.token, stranger["username"], level["id"])
        allowed = assign(admin.token, own["username"], level["id"])

        assert refused.status_code == status.HTTP_404_NOT_FOUND
        assert allowed.status_code == status.HTTP_200_OK, allowed.text
    finally:
        assign(access_token, own["username"], None)
        delete_user(access_token, own["username"])
        delete_user(access_token, stranger["username"])
        admin.close()
        delete_level(access_token, level["id"])
