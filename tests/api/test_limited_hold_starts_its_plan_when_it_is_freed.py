import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import status
from sqlalchemy import select, update

from app.db.models import User, UserStatus
from tests.api import TestSession, client
from tests.api.helpers import (
    auth_headers,
    create_core,
    create_group,
    create_user_template,
    delete_core,
    delete_group,
    delete_user_template,
    unique_name,
)

ONE_DAY = 24 * 60 * 60
ONE_MB = 1024 * 1024
LOW = ONE_MB // 4
USED = ONE_MB // 2
HIGH = 5 * ONE_MB
CLOCK_SLACK = timedelta(seconds=2)
PATHS = ["modify_raise", "bulk_data_limit_raise", "single_reset", "bulk_reset", "reset_all"]
SQL_PATHS = ["bulk_data_limit_raise", "single_reset", "bulk_reset", "reset_all"]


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


def _user(access_token: str, username: str, **stored) -> int:
    created = _ok(
        client.post(
            "/api/user",
            headers=auth_headers(access_token),
            json={
                "username": username,
                "proxy_settings": {},
                "status": "on_hold",
                "on_hold_expire_duration": ONE_DAY,
                "data_limit": HIGH,
                "data_limit_reset_strategy": "no_reset",
            },
        )
    )
    _write(created["id"], **stored)
    return created["id"]


def _limited_hold(access_token: str, username: str) -> int:
    return _user(
        access_token,
        username,
        status=UserStatus.limited,
        expire=None,
        on_hold_expire_duration=ONE_DAY,
        on_hold_timeout=datetime.now(UTC) + timedelta(days=3),
        data_limit=LOW,
        used_traffic=USED,
    )


def _free(access_token: str, path: str, username: str, user_id: int) -> None:
    headers = auth_headers(access_token)
    if path == "modify_raise":
        _ok(client.put(f"/api/user/{username}", headers=headers, json={"data_limit": HIGH}))
    elif path == "bulk_data_limit_raise":
        _ok(client.post("/api/users/bulk/data_limit", headers=headers, json={"amount": HIGH, "users": [user_id]}))
    elif path == "single_reset":
        _ok(client.post(f"/api/user/{username}/reset", headers=headers))
    elif path == "bulk_reset":
        _ok(client.post("/api/users/bulk/reset", headers=headers, json={"ids": [user_id]}))
    else:
        _ok(client.post("/api/users/reset", headers=headers))


def _started_inside(expire: datetime | None, window: list[datetime]) -> bool:
    if expire is None:
        return False
    started = expire - timedelta(seconds=ONE_DAY)
    return window[0] - CLOCK_SLACK <= started <= window[-1] + CLOCK_SLACK


@pytest.mark.parametrize("path", PATHS)
def test_freeing_a_limited_hold_whose_plan_never_started_starts_its_plan(access_token, path):
    username = unique_name(f"limited_hold_{path}")
    try:
        user_id = _limited_hold(access_token, username)
        window = [datetime.now(UTC)]
        _free(access_token, path, username, user_id)
        window.append(datetime.now(UTC))

        freed = _stored(user_id)
        assert {
            "status": freed.status,
            "expire is the time it was freed plus the on-hold duration": _started_inside(freed.expire, window),
            "on_hold_expire_duration": freed.on_hold_expire_duration,
            "on_hold_timeout": freed.on_hold_timeout,
        } == {
            "status": UserStatus.active,
            "expire is the time it was freed plus the on-hold duration": True,
            "on_hold_expire_duration": None,
            "on_hold_timeout": None,
        }, freed
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))


@pytest.mark.parametrize("path", PATHS)
def test_control_freeing_a_limited_user_whose_plan_started_keeps_its_expire(access_token, path):
    username = unique_name(f"limited_started_{path}")
    expire = (datetime.now(UTC) + timedelta(days=10)).replace(microsecond=0)
    try:
        user_id = _user(
            access_token,
            username,
            status=UserStatus.limited,
            expire=expire,
            on_hold_expire_duration=None,
            on_hold_timeout=None,
            data_limit=LOW,
            used_traffic=USED,
        )

        _free(access_token, path, username, user_id)

        freed = _stored(user_id)
        assert (freed.status, freed.expire, freed.on_hold_expire_duration) == (UserStatus.active, expire, None)
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))


@pytest.mark.parametrize("path", PATHS)
def test_control_freeing_a_limited_user_without_an_on_hold_duration_keeps_no_expire(access_token, path):
    username = unique_name(f"limited_unlimited_{path}")
    try:
        user_id = _user(
            access_token,
            username,
            status=UserStatus.limited,
            expire=None,
            on_hold_expire_duration=None,
            on_hold_timeout=datetime.now(UTC) + timedelta(days=3),
            data_limit=LOW,
            used_traffic=USED,
        )

        _free(access_token, path, username, user_id)

        freed = _stored(user_id)
        assert (freed.status, freed.expire, freed.on_hold_expire_duration) == (UserStatus.active, None, None)
        assert freed.on_hold_timeout is not None
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))


def test_a_data_limit_equal_to_the_usage_of_an_on_hold_user_starts_its_plan_and_limits_it(access_token):
    username = unique_name("on_hold_limit_equals_usage")
    try:
        user_id = _user(access_token, username, used_traffic=USED)
        window = [datetime.now(UTC)]
        answered = _ok(
            client.put(f"/api/user/{username}", headers=auth_headers(access_token), json={"data_limit": USED})
        )
        window.append(datetime.now(UTC))

        assert answered["status"] == "limited", answered
        stored = _stored(user_id)
        assert (stored.status, stored.on_hold_expire_duration, stored.on_hold_timeout, stored.data_limit) == (
            UserStatus.limited,
            None,
            None,
            USED,
        )
        assert _started_inside(stored.expire, window), stored
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))


@pytest.mark.parametrize("path", PATHS)
def test_control_freeing_a_limited_user_with_an_expire_and_an_on_hold_duration_keeps_its_expire(access_token, path):
    username = unique_name(f"limited_expire_and_duration_{path}")
    expire = (datetime.now(UTC) + timedelta(days=10)).replace(microsecond=0)
    try:
        user_id = _user(
            access_token,
            username,
            status=UserStatus.limited,
            expire=expire,
            on_hold_expire_duration=ONE_DAY,
            data_limit=LOW,
            used_traffic=USED,
        )

        _free(access_token, path, username, user_id)

        freed = _stored(user_id)
        assert (freed.status, freed.expire, freed.on_hold_expire_duration) == (UserStatus.active, expire, ONE_DAY)
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))


@pytest.mark.parametrize("path", SQL_PATHS)
def test_control_freeing_paths_leave_a_never_started_on_hold_user_alone(access_token, path):
    username = unique_name(f"on_hold_left_alone_{path}")
    timeout = datetime.now(UTC) + timedelta(days=3)
    try:
        user_id = _user(access_token, username, used_traffic=LOW, on_hold_timeout=timeout)

        _free(access_token, path, username, user_id)

        stored = _stored(user_id)
        assert (stored.status, stored.expire, stored.on_hold_expire_duration) == (UserStatus.on_hold, None, ONE_DAY)
        assert stored.on_hold_timeout is not None
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))


def test_control_a_bulk_raise_that_leaves_a_limited_hold_at_its_usage_does_not_start_its_plan(access_token):
    username = unique_name("limited_hold_raised_to_its_usage")
    try:
        user_id = _limited_hold(access_token, username)

        _ok(
            client.post(
                "/api/users/bulk/data_limit",
                headers=auth_headers(access_token),
                json={"amount": USED - LOW, "users": [user_id]},
            )
        )

        stored = _stored(user_id)
        assert (stored.status, stored.expire, stored.on_hold_expire_duration, stored.data_limit) == (
            UserStatus.limited,
            None,
            ONE_DAY,
            USED,
        )
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))


def test_activating_a_next_plan_without_expire_on_a_limited_hold_keeps_no_expire(access_token):
    username = unique_name("limited_hold_next_plan")
    try:
        user_id = _limited_hold(access_token, username)
        _ok(
            client.put(
                f"/api/user/{username}",
                headers=auth_headers(access_token),
                json={"next_plan": {"data_limit": HIGH, "expire": None, "add_remaining_traffic": False}},
            )
        )

        _ok(client.post(f"/api/user/{username}/active_next", headers=auth_headers(access_token)))

        stored = _stored(user_id)
        assert (
            stored.status,
            stored.data_limit,
            stored.used_traffic,
            stored.expire,
            stored.on_hold_expire_duration,
        ) == (
            UserStatus.active,
            HIGH,
            0,
            None,
            None,
        )
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))


def _template(access_token: str, status_value: str, expire_duration: int) -> tuple[dict, dict, dict]:
    core = create_core(access_token)
    group = create_group(access_token, name=unique_name("limited_hold_group"))
    template = create_user_template(
        access_token,
        group_ids=[group["id"]],
        data_limit=HIGH,
        expire_duration=expire_duration,
        status_value=status_value,
        reset_usages=True,
    )
    return core, group, template


def _apply_template(access_token: str, route: str, username: str, user_id: int, template_id: int) -> None:
    if route == "single":
        _ok(
            client.put(
                f"/api/user/from_template/{username}",
                headers=auth_headers(access_token),
                json={"user_template_id": template_id},
            )
        )
    else:
        _ok(
            client.post(
                "/api/users/bulk/apply_template",
                headers=auth_headers(access_token),
                json={"ids": [user_id], "user_template_id": template_id},
            )
        )


def _limited_hold_in(access_token: str, username: str, group_id: int) -> int:
    created = _ok(
        client.post(
            "/api/user",
            headers=auth_headers(access_token),
            json={
                "username": username,
                "proxy_settings": {},
                "status": "on_hold",
                "on_hold_expire_duration": ONE_DAY,
                "data_limit": HIGH,
                "data_limit_reset_strategy": "no_reset",
                "group_ids": [group_id],
            },
        )
    )
    _write(
        created["id"],
        status=UserStatus.limited,
        expire=None,
        on_hold_expire_duration=ONE_DAY,
        data_limit=LOW,
        used_traffic=USED,
    )
    return created["id"]


def test_control_activating_an_on_hold_template_next_plan_on_a_limited_hold_keeps_it_on_hold(access_token):
    core, group, template = _template(access_token, "on_hold", ONE_DAY)
    username = unique_name("limited_hold_template_next_plan")
    try:
        user_id = _limited_hold_in(access_token, username, group["id"])
        _ok(
            client.put(
                f"/api/user/{username}",
                headers=auth_headers(access_token),
                json={"next_plan": {"user_template_id": template["id"], "add_remaining_traffic": False}},
            )
        )

        _ok(client.post(f"/api/user/{username}/active_next", headers=auth_headers(access_token)))

        stored = _stored(user_id)
        assert (stored.status, stored.expire, stored.on_hold_expire_duration) == (UserStatus.on_hold, None, ONE_DAY)
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))
        delete_user_template(access_token, template["id"])
        delete_group(access_token, group["id"])
        delete_core(access_token, core["id"])


@pytest.mark.parametrize("route", ["single", "bulk"])
def test_control_an_on_hold_template_with_reset_on_a_limited_hold_keeps_it_on_hold(access_token, route):
    core, group, template = _template(access_token, "on_hold", 2 * ONE_DAY)
    username = unique_name(f"limited_hold_template_{route}")
    try:
        user_id = _limited_hold_in(access_token, username, group["id"])

        _apply_template(access_token, route, username, user_id, template["id"])

        stored = _stored(user_id)
        assert (stored.status, stored.expire, stored.on_hold_expire_duration, stored.used_traffic) == (
            UserStatus.on_hold,
            None,
            2 * ONE_DAY,
            0,
        )
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))
        delete_user_template(access_token, template["id"])
        delete_group(access_token, group["id"])
        delete_core(access_token, core["id"])


@pytest.mark.parametrize("route", ["single", "bulk"])
def test_control_an_active_template_without_expire_with_reset_on_a_limited_hold_leaves_no_expire(access_token, route):
    core, group, template = _template(access_token, "active", 0)
    username = unique_name(f"limited_hold_unlimited_template_{route}")
    try:
        user_id = _limited_hold_in(access_token, username, group["id"])

        _apply_template(access_token, route, username, user_id, template["id"])

        stored = _stored(user_id)
        assert (stored.status, stored.expire, stored.on_hold_expire_duration, stored.used_traffic) == (
            UserStatus.active,
            None,
            None,
            0,
        )
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))
        delete_user_template(access_token, template["id"])
        delete_group(access_token, group["id"])
        delete_core(access_token, core["id"])
