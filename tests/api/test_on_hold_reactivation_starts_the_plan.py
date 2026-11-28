import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import status
from sqlalchemy import select, update

from app.db.models import User, UserStatus
from tests.api import TestSession, client
from tests.api.helpers import auth_headers, create_admin, delete_admin, unique_name

ONE_DAY = 24 * 60 * 60
ONE_MB = 1024 * 1024
LOWERED = ONE_MB
USED = ONE_MB + ONE_MB // 2
RAISED = 5 * ONE_MB
CLOCK_SLACK = timedelta(seconds=2)


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def _stored(user_id: int) -> SimpleNamespace:
    async def read():
        async with TestSession() as session:
            return (
                await session.execute(
                    select(
                        User.status,
                        User.expire,
                        User.on_hold_expire_duration,
                        User.on_hold_timeout,
                        User.data_limit,
                        User.used_traffic,
                    ).where(User.id == user_id)
                )
            ).one()

    row = asyncio.run(read())
    return SimpleNamespace(
        status=row.status,
        expire=_aware(row.expire),
        on_hold_expire_duration=row.on_hold_expire_duration,
        on_hold_timeout=row.on_hold_timeout,
        data_limit=row.data_limit,
        used_traffic=int(row.used_traffic),
    )


def _write(user_id: int, **values) -> None:
    async def write():
        async with TestSession() as session:
            await session.execute(update(User).where(User.id == user_id).values(**values))
            await session.commit()

    asyncio.run(write())


def _ok(response) -> dict:
    assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), response.text
    return response.json()


def _disabled_hold_over_its_limit(access_token: str, username: str, *, used: int = USED) -> int:
    created = _ok(
        client.post(
            "/api/user",
            headers=auth_headers(access_token),
            json={
                "username": username,
                "proxy_settings": {},
                "status": "on_hold",
                "on_hold_expire_duration": ONE_DAY,
                "on_hold_timeout": 3 * ONE_DAY,
                "data_limit": RAISED,
                "data_limit_reset_strategy": "no_reset",
            },
        )
    )
    user_id = created["id"]
    _write(user_id, used_traffic=used)
    _ok(client.put(f"/api/user/{username}/disabled", headers=auth_headers(access_token), json={"disabled": True}))
    _ok(client.put(f"/api/user/{username}", headers=auth_headers(access_token), json={"data_limit": LOWERED}))
    held = _stored(user_id)
    assert (held.status, held.expire, held.on_hold_expire_duration, held.data_limit, held.used_traffic) == (
        UserStatus.disabled,
        None,
        ONE_DAY,
        LOWERED,
        used,
    )
    return user_id


def _admin_owning(access_token: str, user_id: int) -> dict:
    admin = create_admin(access_token)
    _write(user_id, admin_id=admin["id"])
    return admin


def _enable(access_token: str, path: str, username: str, user_id: int) -> None:
    headers = auth_headers(access_token)
    if path == "modify_status_active":
        _ok(client.put(f"/api/user/{username}", headers=headers, json={"status": "active"}))
    elif path == "disabled_toggle":
        _ok(client.put(f"/api/user/{username}/disabled", headers=headers, json={"disabled": False}))
    elif path == "bulk_enable":
        _ok(client.post("/api/users/bulk/enable", headers=headers, json={"ids": [user_id]}))
    else:
        admin = _admin_owning(access_token, user_id)
        try:
            _ok(client.post(f"/api/admin/{admin['username']}/users/activate", headers=headers))
        finally:
            _write(user_id, admin_id=None)
            delete_admin(access_token, admin["username"])


PATHS = ["modify_status_active", "disabled_toggle", "bulk_enable", "admin_activate_all"]


def _started_inside(expire: datetime | None, window: list[datetime]) -> bool:
    if expire is None:
        return False
    started = expire - timedelta(seconds=ONE_DAY)
    return window[0] - CLOCK_SLACK <= started <= window[-1] + CLOCK_SLACK


@pytest.mark.parametrize("path", PATHS)
def test_enabling_a_disabled_hold_over_its_limit_starts_its_plan_then_limits_it(access_token, path):
    username = unique_name(f"reenabled_{path}")
    try:
        user_id = _disabled_hold_over_its_limit(access_token, username)
        window = [datetime.now(UTC)]
        _enable(access_token, path, username, user_id)
        window.append(datetime.now(UTC))

        enabled = _stored(user_id)
        assert {
            "status": enabled.status,
            "expire is the enable time plus the on-hold duration": _started_inside(enabled.expire, window),
            "on_hold_expire_duration": enabled.on_hold_expire_duration,
            "on_hold_timeout": enabled.on_hold_timeout,
        } == {
            "status": UserStatus.limited,
            "expire is the enable time plus the on-hold duration": True,
            "on_hold_expire_duration": None,
            "on_hold_timeout": None,
        }, enabled

        raised = _ok(
            client.put(f"/api/user/{username}", headers=auth_headers(access_token), json={"data_limit": RAISED})
        )
        assert raised["status"] == "active", raised
        assert raised["expire"] is not None, (
            f"user {username} is active with expire None after {path}: it never expires"
        )
        assert _aware(datetime.fromisoformat(raised["expire"])) == enabled.expire
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))


def test_enabling_and_raising_the_limit_in_one_request_puts_the_hold_back_on_hold(access_token):
    username = unique_name("reenabled_and_raised")
    try:
        user_id = _disabled_hold_over_its_limit(access_token, username)

        body = _ok(
            client.put(
                f"/api/user/{username}",
                headers=auth_headers(access_token),
                json={"status": "active", "data_limit": RAISED},
            )
        )

        assert (body["status"], body["expire"]) != ("active", None), body
        stored = _stored(user_id)
        assert (stored.status, stored.expire, stored.on_hold_expire_duration, stored.data_limit) == (
            UserStatus.on_hold,
            None,
            ONE_DAY,
            RAISED,
        )
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))


def test_enabling_with_a_limit_still_below_the_usage_starts_the_plan_then_limits_it(access_token):
    username = unique_name("reenabled_still_over")
    try:
        user_id = _disabled_hold_over_its_limit(access_token, username)
        window = [datetime.now(UTC)]
        _ok(
            client.put(
                f"/api/user/{username}",
                headers=auth_headers(access_token),
                json={"status": "active", "data_limit": USED - 1},
            )
        )
        window.append(datetime.now(UTC))

        stored = _stored(user_id)
        assert (stored.status, stored.on_hold_expire_duration, stored.on_hold_timeout, stored.data_limit) == (
            UserStatus.limited,
            None,
            None,
            USED - 1,
        )
        assert _started_inside(stored.expire, window), stored
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))


@pytest.mark.parametrize("path", PATHS)
def test_control_a_disabled_hold_under_its_limit_goes_back_on_hold(access_token, path):
    username = unique_name(f"reenabled_under_{path}")
    try:
        user_id = _disabled_hold_over_its_limit(access_token, username, used=LOWERED // 2)

        _enable(access_token, path, username, user_id)

        stored = _stored(user_id)
        assert (stored.status, stored.expire, stored.on_hold_expire_duration) == (UserStatus.on_hold, None, ONE_DAY)
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))


@pytest.mark.parametrize("path", PATHS)
def test_control_a_disabled_user_whose_plan_started_keeps_its_expire(access_token, path):
    username = unique_name(f"reenabled_started_{path}")
    expire = (datetime.now(UTC) + timedelta(days=10)).replace(microsecond=0)
    try:
        user_id = _disabled_hold_over_its_limit(access_token, username)
        _write(user_id, expire=expire, on_hold_expire_duration=None, on_hold_timeout=None)

        _enable(access_token, path, username, user_id)

        stored = _stored(user_id)
        assert (stored.status, stored.expire, stored.on_hold_expire_duration) == (UserStatus.limited, expire, None)
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))
