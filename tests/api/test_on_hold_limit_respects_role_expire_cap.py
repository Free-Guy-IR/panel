import asyncio
from datetime import UTC, datetime, timedelta

from fastapi import status
from sqlalchemy import select, update

from app.db.models import User, UserStatus
from app.fork.jobs import usage_limits
from app.jobs import review_users
from tests.api import TestSession, client
from tests.api.helpers import auth_headers, create_admin, delete_admin, unique_name

ONE_DAY = 24 * 60 * 60
ONE_MB = 1024 * 1024
CLOCK_SLACK = timedelta(seconds=2)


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


def _bill_like_the_usage_tick(monkeypatch, user_id: int, used: int) -> list[datetime]:
    async def no_push(users):
        return None

    async def no_notify(*args, **kwargs):
        return None

    monkeypatch.setattr(review_users, "sync_users", no_push)
    monkeypatch.setattr(review_users, "_notify_status_change", no_notify)
    monkeypatch.setattr(usage_limits, "GetDB", TestSession)

    async def bill_then_enforce() -> list[datetime]:
        async with TestSession() as session:
            await session.execute(
                update(User).where(User.id == user_id).values(used_traffic=used, online_at=datetime.now(UTC))
            )
            await session.commit()
        window = [datetime.now(UTC)]
        await usage_limits.enforce_user_limits_now([user_id])
        window.append(datetime.now(UTC))
        return window

    return asyncio.run(bill_then_enforce())


def _stored(user_id: int):
    async def read():
        async with TestSession() as session:
            return (
                await session.execute(
                    select(User.status, User.expire, User.on_hold_expire_duration).where(User.id == user_id)
                )
            ).one()

    return asyncio.run(read())


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def test_raising_the_limit_of_an_on_hold_user_limited_by_the_tick_keeps_the_role_expire_cap(access_token, monkeypatch):
    role = _role_capping_expire_at_one_day(access_token)
    admin = create_admin(access_token, role_id=role["id"])
    reseller_token = _login(admin["username"], admin["password"])
    username = unique_name("on_hold_trial")
    try:
        created = client.post(
            "/api/user",
            headers=auth_headers(reseller_token),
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

        window = _bill_like_the_usage_tick(monkeypatch, user_id, 2 * ONE_MB)
        assert _stored(user_id).status == UserStatus.limited

        raised = client.put(
            f"/api/user/{username}",
            headers=auth_headers(reseller_token),
            json={"data_limit": 5 * ONE_MB},
        )
        assert raised.status_code == status.HTTP_200_OK, raised.text
        body = raised.json()
        assert body["status"] == "active", body
        assert body["expire"] is not None, (
            f"a reseller whose role caps expire at {ONE_DAY}s now holds user {username} "
            f"with status={body['status']} expire={body['expire']}: it never expires"
        )
        expire = _aware(datetime.fromisoformat(body["expire"]))
        started = expire - timedelta(seconds=ONE_DAY)
        assert window[0] - CLOCK_SLACK <= started <= window[-1] + CLOCK_SLACK, (window, body["expire"])
        assert _stored(user_id).on_hold_expire_duration is None
    finally:
        client.delete(f"/api/user/{username}", headers=auth_headers(access_token))
        delete_admin(access_token, admin["username"])
        client.delete(f"/api/admin-role/{role['id']}", headers=auth_headers(access_token))
