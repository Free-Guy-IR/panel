import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import status
from sqlalchemy import select, update

from app.db.models import User, users_groups_association
from app.fork.operation import speed_push
from tests.api import TestSession
from tests.api.helpers import create_core, create_group, create_user, delete_core, delete_group, delete_user
from tests.fork.speed_helpers import assign, create_level, delete_level

USED_TRAFFIC = 123_456_789


@pytest.fixture(autouse=True)
def no_push(monkeypatch):
    monkeypatch.setattr(speed_push, "schedule_push", lambda entries: None)


def _set_used_traffic(user_id: int) -> None:
    async def _write():
        async with TestSession() as db:
            await db.execute(update(User).where(User.id == user_id).values(used_traffic=USED_TRAFFIC))
            await db.commit()

    asyncio.run(_write())


def _stored(user_id: int) -> tuple[dict, list[int]]:
    async def _read():
        async with TestSession() as db:
            row = (await db.execute(select(User.__table__).where(User.__table__.c.id == user_id))).mappings().one()
            groups = (
                (
                    await db.execute(
                        select(users_groups_association.c.groups_id)
                        .where(users_groups_association.c.user_id == user_id)
                        .order_by(users_groups_association.c.groups_id)
                    )
                )
                .scalars()
                .all()
            )
            return dict(row), list(groups)

    return asyncio.run(_read())


def test_assigning_changing_and_clearing_a_level_leave_every_user_field_alone(access_token):
    core = create_core(access_token)
    group = create_group(access_token)
    expire = (datetime.now(UTC) + timedelta(days=29, hours=23)).replace(microsecond=0)
    user = create_user(
        access_token,
        group_ids=[group["id"]],
        payload={
            "data_limit": 5 * 1024**3,
            "expire": expire.isoformat(),
            "hwid_limit": 3,
            "note": "speed cap neighbour fields",
        },
    )
    slow = create_level(access_token, down_mbps=10)
    fast = create_level(access_token, down_mbps=40, up_mbps=8)
    try:
        _set_used_traffic(user["id"])
        before = _stored(user["id"])
        assert before[0]["used_traffic"] == USED_TRAFFIC
        assert before[0]["data_limit"] == 5 * 1024**3
        assert before[0]["hwid_limit"] == 3
        assert before[1] == [group["id"]]

        for level_id in (slow["id"], fast["id"], None):
            changed = assign(access_token, user["username"], level_id)

            assert changed.status_code == status.HTTP_200_OK, changed.text
            assert _stored(user["id"]) == before
    finally:
        assign(access_token, user["username"], None)
        delete_user(access_token, user["username"])
        delete_group(access_token, group["id"])
        delete_core(access_token, core["id"])
        delete_level(access_token, slow["id"])
        delete_level(access_token, fast["id"])
