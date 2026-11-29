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
EXPLICIT_IN = timedelta(hours=6)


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


def _lower_with_an_explicit_expire(token: str, username: str, *, send_duration: bool) -> None:
    created = client.post(
        "/api/user",
        headers=auth_headers(token),
        json={
            "username": username,
            "proxy_settings": {},
            "status": "on_hold",
            "on_hold_expire_duration": ONE_DAY,
            "data_limit": ONE_MB,
            "data_limit_reset_strategy": "no_reset",
        },
    )
    assert created.status_code == status.HTTP_201_CREATED, created.text
    user_id = created.json()["id"]
    _bill(user_id, ONE_MB // 2)
    explicit = (datetime.now(UTC) + EXPLICIT_IN).replace(microsecond=0)
    body = {"expire": explicit.isoformat(), "data_limit": ONE_MB // 4}
    if send_duration:
        body["on_hold_expire_duration"] = ONE_DAY

    window = [datetime.now(UTC)]
    response = client.put(f"/api/user/{username}", headers=auth_headers(token), json=body)
    window.append(datetime.now(UTC))

    assert response.status_code == status.HTTP_200_OK, response.text
    answered = response.json()
    assert answered["status"] == "limited", answered
    expire = _aware(datetime.fromisoformat(answered["expire"]))
    started = expire - timedelta(seconds=ONE_DAY)
    assert window[0] - CLOCK_SLACK <= started <= window[-1] + CLOCK_SLACK, (window, answered["expire"])
    assert abs(expire - explicit) > CLOCK_SLACK, (explicit, answered["expire"])
    stored = _stored(user_id)
    assert (stored.status, _aware(stored.expire), stored.on_hold_expire_duration, stored.on_hold_timeout) == (
        UserStatus.limited,
        expire,
        None,
        None,
    )


def test_an_owner_explicit_expire_sent_with_the_lowered_limit_gives_way_to_the_plan_start(access_token):
    username = unique_name("explicit_expire_owner")
    try:
        _lower_with_an_explicit_expire(access_token, username, send_duration=False)
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))


@pytest.mark.parametrize("send_duration", [True, False])
def test_a_reseller_explicit_expire_sent_with_the_lowered_limit_gives_way_to_the_plan_start(
    access_token, send_duration
):
    role = _role_capping_expire_at_one_day(access_token)
    admin = create_admin(access_token, role_id=role["id"])
    username = unique_name("explicit_expire_reseller")
    try:
        token = _login(admin["username"], admin["password"])
        if send_duration:
            _lower_with_an_explicit_expire(token, username, send_duration=True)
        else:
            created = client.post(
                "/api/user",
                headers=auth_headers(token),
                json={
                    "username": username,
                    "proxy_settings": {},
                    "status": "on_hold",
                    "on_hold_expire_duration": ONE_DAY,
                    "data_limit": ONE_MB,
                    "data_limit_reset_strategy": "no_reset",
                },
            )
            assert created.status_code == status.HTTP_201_CREATED, created.text
            explicit = (datetime.now(UTC) + EXPLICIT_IN).replace(microsecond=0)
            refused = client.put(
                f"/api/user/{username}",
                headers=auth_headers(token),
                json={"expire": explicit.isoformat(), "data_limit": ONE_MB // 4},
            )
            assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.text
            assert "On-hold duration cannot be unlimited" in refused.text, refused.text
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))
        delete_admin(access_token, admin["username"])
        client.delete(f"/api/admin-role/{role['id']}", headers=auth_headers(access_token))
