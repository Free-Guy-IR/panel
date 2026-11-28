import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import status
from sqlalchemy import select, update

from app.db.models import User, UserStatus
from tests.api import TestSession, client
from tests.api.helpers import auth_headers, create_admin, delete_admin, unique_name

ONE_DAY = 24 * 60 * 60
ONE_MB = 1024 * 1024
CLOCK_SLACK = timedelta(seconds=2)

ROUTES = {
    "on_hold_user_lowered_below_its_usage": (
        {"status": "on_hold", "on_hold_expire_duration": ONE_DAY, "on_hold_timeout": 3 * ONE_DAY},
        {"data_limit": ONE_MB // 4},
    ),
    "active_user_put_back_on_hold_below_its_usage": (
        {"status": "active", "expire_in_seconds": ONE_DAY // 2},
        {"status": "on_hold", "on_hold_expire_duration": ONE_DAY, "data_limit": ONE_MB // 4},
    ),
}


def _login(username: str, password: str) -> str:
    response = client.post(
        "/api/admin/token",
        data={"username": username, "password": password, "grant_type": "password"},
    )
    assert response.status_code == status.HTTP_200_OK
    return response.json()["access_token"]


def _role_capping_expire_at_one_day(access_token: str) -> dict:
    response = client.post(
        "/api/admin-role",
        headers=auth_headers(access_token),
        json={
            "name": unique_name("one_day_reseller"),
            "permissions": {"users": {"create": True, "read": True, "update": True, "delete": True}},
            "limits": {
                "max_users": None,
                "data_limit_min": None,
                "data_limit_max": 10 * ONE_MB,
                "expire_min": None,
                "expire_max": ONE_DAY,
                "min_hwid_per_user": None,
                "max_hwid_per_user": None,
            },
            "features": {"can_use_reset_strategy": True, "can_use_next_plan": True},
            "access": {"require_template": False, "allowed_template_ids": None, "allowed_group_ids": None},
        },
    )
    assert response.status_code == status.HTTP_201_CREATED, response.text
    return response.json()


def _bill(user_id: int, used: int) -> None:
    async def write():
        async with TestSession() as session:
            await session.execute(update(User).where(User.id == user_id).values(used_traffic=used))
            await session.commit()

    asyncio.run(write())


def _stored(user_id: int):
    async def read():
        async with TestSession() as session:
            return (
                await session.execute(
                    select(User.status, User.expire, User.on_hold_expire_duration, User.on_hold_timeout).where(
                        User.id == user_id
                    )
                )
            ).one()

    return asyncio.run(read())


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _put(token: str, username: str, body: dict) -> tuple[dict, list[datetime]]:
    window = [datetime.now(UTC)]
    response = client.put(f"/api/user/{username}", headers=auth_headers(token), json=body)
    window.append(datetime.now(UTC))
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json(), window


def _create(token: str, username: str, created_as: dict) -> int:
    body = {
        "username": username,
        "proxy_settings": {},
        "data_limit": ONE_MB,
        "data_limit_reset_strategy": "no_reset",
        **{key: value for key, value in created_as.items() if key != "expire_in_seconds"},
    }
    if "expire_in_seconds" in created_as:
        body["expire"] = (datetime.now(UTC) + timedelta(seconds=created_as["expire_in_seconds"])).isoformat()
    created = client.post("/api/user", headers=auth_headers(token), json=body)
    assert created.status_code == status.HTTP_201_CREATED, created.text
    return created.json()["id"]


def _assert_within_one_day_of(expire: datetime, window: list[datetime]) -> None:
    assert expire - window[-1] <= timedelta(seconds=ONE_DAY) + CLOCK_SLACK, (window, expire)


def _limit_then_raise_a_billed_user(token: str, username: str, route: str) -> None:
    created_as, limiting_request = ROUTES[route]
    user_id = _create(token, username, created_as)
    _bill(user_id, ONE_MB // 2)

    lowered, window = _put(token, username, limiting_request)

    assert lowered["status"] == "limited", lowered
    assert lowered["expire"] is not None, (
        f"user {username} was limited with expire={lowered['expire']} and "
        f"on_hold_expire_duration={lowered['on_hold_expire_duration']}: its plan never started"
    )
    expire = _aware(datetime.fromisoformat(lowered["expire"]))
    started = expire - timedelta(seconds=ONE_DAY)
    assert window[0] - CLOCK_SLACK <= started <= window[-1] + CLOCK_SLACK, (window, lowered["expire"])
    _assert_within_one_day_of(expire, window)
    stored = _stored(user_id)
    assert (stored.status, stored.on_hold_expire_duration, stored.on_hold_timeout) == (UserStatus.limited, None, None)

    raised, raise_window = _put(token, username, {"data_limit": 5 * ONE_MB})

    assert raised["status"] == "active", raised
    assert raised["expire"] is not None, (
        f"user {username} is active with expire={raised['expire']} after its limit was raised: it never expires"
    )
    assert _aware(datetime.fromisoformat(raised["expire"])) == expire
    _assert_within_one_day_of(expire, raise_window)


@pytest.mark.parametrize("route", list(ROUTES))
def test_a_reseller_capped_at_one_day_cannot_reach_a_user_that_never_expires(access_token, route):
    role = _role_capping_expire_at_one_day(access_token)
    admin = create_admin(access_token, role_id=role["id"])
    username = unique_name("on_hold_lowered")
    try:
        _limit_then_raise_a_billed_user(_login(admin["username"], admin["password"]), username, route)
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))
        delete_admin(access_token, admin["username"])
        client.delete(f"/api/admin-role/{role['id']}", headers=auth_headers(access_token))


@pytest.mark.parametrize("route", list(ROUTES))
def test_an_owner_limiting_an_on_hold_user_starts_its_plan(access_token, route):
    username = unique_name("on_hold_lowered_by_owner")
    try:
        _limit_then_raise_a_billed_user(access_token, username, route)
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))
