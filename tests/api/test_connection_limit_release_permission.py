from contextlib import contextmanager

from fastapi import status

from tests.api import client
from tests.api.helpers import auth_headers, create_admin, delete_admin, unique_name


def _login(username: str, password: str) -> str:
    response = client.post(
        "/api/admin/token",
        data={"username": username, "password": password, "grant_type": "password"},
    )
    assert response.status_code == status.HTTP_200_OK
    return response.json()["access_token"]


@contextmanager
def _operator_with_settings(access_token: str, settings_permissions: dict):
    role = client.post(
        "/api/admin-role",
        headers=auth_headers(access_token),
        json={
            "name": unique_name("limiter_operator"),
            "permissions": {
                "settings": settings_permissions,
                "users": {"create": True, "read": True, "update": True, "delete": True},
            },
            "limits": {},
            "features": {"can_use_reset_strategy": True, "can_use_next_plan": True},
            "access": {"require_template": False, "allowed_template_ids": None, "allowed_group_ids": None},
        },
    )
    assert role.status_code == status.HTTP_201_CREATED, role.text
    admin = create_admin(access_token, role_id=role.json()["id"])
    username = unique_name("limited_user")
    try:
        token = _login(admin["username"], admin["password"])
        created = client.post(
            "/api/user",
            headers=auth_headers(access_token),
            json={
                "username": username,
                "proxy_settings": {},
                "data_limit": 1024 * 1024,
                "data_limit_reset_strategy": "no_reset",
                "status": "active",
            },
        )
        assert created.status_code == status.HTTP_201_CREATED, created.text
        user_id = created.json()["id"]
        override = client.put(
            f"/api/connection-limit/overrides/{user_id}",
            headers=auth_headers(access_token),
            json={"ip_limit": 2, "exempt": False, "note": None},
        )
        assert override.status_code == status.HTTP_200_OK, override.text
        yield token, user_id
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))
        delete_admin(access_token, admin["username"])
        client.delete(f"/api/admin-role/{role.json()['id']}", headers=auth_headers(access_token))


def test_a_role_granted_settings_update_can_release_a_connection_violation(access_token):
    with _operator_with_settings(access_token, {"read": True, "update": True}) as (token, user_id):
        released = client.post(f"/api/connection-limit/violations/{user_id}/release", headers=auth_headers(token))
    assert released.status_code == status.HTTP_204_NO_CONTENT, (
        f"release answered {released.status_code} {released.text} to a role that holds settings.update"
    )


def test_control_a_role_without_settings_update_cannot_release_a_connection_violation(access_token):
    with _operator_with_settings(access_token, {"read": True}) as (token, user_id):
        released = client.post(f"/api/connection-limit/violations/{user_id}/release", headers=auth_headers(token))
    assert released.status_code == status.HTTP_403_FORBIDDEN, released.text
