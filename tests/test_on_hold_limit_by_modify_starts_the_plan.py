from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from app.db.crud.user import get_user_by_id, modify_user, reset_user_data_usage
from app.db.models import User, UserStatus
from app.models.user import UserModify
from tests.test_recorder_harness import recorder_db_fixture, seed_users_and_nodes  # noqa: F401

ON_HOLD_DURATION = 30 * 86400
NEW_ON_HOLD_DURATION = 7 * 86400
DATA_LIMIT = 1000
USED = 500
CLOCK_SLACK = timedelta(seconds=2)


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


async def _user(recorder_db, **values) -> int:
    _, (user_id,), _ = await seed_users_and_nodes(recorder_db, user_count=1, node_count=0)
    async with recorder_db() as session:
        await session.execute(update(User).where(User.id == user_id).values(**values))
        await session.commit()
    return user_id


async def _on_hold_user(recorder_db) -> int:
    return await _user(
        recorder_db,
        status=UserStatus.on_hold,
        expire=None,
        on_hold_expire_duration=ON_HOLD_DURATION,
        on_hold_timeout=datetime.now(UTC) + timedelta(days=3),
        data_limit=DATA_LIMIT,
        used_traffic=USED,
    )


async def _modify(recorder_db, user_id: int, modify: UserModify) -> list[datetime]:
    window = [datetime.now(UTC)]
    async with recorder_db() as session:
        await modify_user(session, await get_user_by_id(session, user_id), modify)
    window.append(datetime.now(UTC))
    return window


async def _stored(recorder_db, user_id: int) -> SimpleNamespace:
    async with recorder_db() as session:
        row = (
            await session.execute(
                select(
                    User.status,
                    User.expire,
                    User.on_hold_expire_duration,
                    User.on_hold_timeout,
                    User.data_limit,
                ).where(User.id == user_id)
            )
        ).one()
    return SimpleNamespace(
        status=row.status,
        expire=_aware(row.expire),
        on_hold_expire_duration=row.on_hold_expire_duration,
        on_hold_timeout=_aware(row.on_hold_timeout),
        data_limit=row.data_limit,
    )


def _started_inside(expire: datetime | None, window: list[datetime], duration: int) -> bool:
    if expire is None:
        return False
    started = expire - timedelta(seconds=duration)
    return window[0] - CLOCK_SLACK <= started <= window[-1] + CLOCK_SLACK


def _plan_of(stored: SimpleNamespace, window: list[datetime], duration: int) -> dict:
    return {
        "status": stored.status,
        "expire is the limit time plus the on-hold duration": _started_inside(stored.expire, window, duration),
        "on_hold_expire_duration": stored.on_hold_expire_duration,
        "on_hold_timeout": stored.on_hold_timeout,
    }


STARTED_AND_LIMITED = {
    "status": UserStatus.limited,
    "expire is the limit time plus the on-hold duration": True,
    "on_hold_expire_duration": None,
    "on_hold_timeout": None,
}


@pytest.mark.asyncio
async def test_lowering_the_data_limit_of_an_on_hold_user_below_its_usage_starts_its_plan(recorder_db):
    user_id = await _on_hold_user(recorder_db)

    window = await _modify(recorder_db, user_id, UserModify(data_limit=USED // 2))

    limited = await _stored(recorder_db, user_id)
    assert _plan_of(limited, window, ON_HOLD_DURATION) == STARTED_AND_LIMITED

    await _modify(recorder_db, user_id, UserModify(data_limit=10 * DATA_LIMIT))

    raised = await _stored(recorder_db, user_id)
    assert (raised.status, raised.expire, raised.data_limit) == (UserStatus.active, limited.expire, 10 * DATA_LIMIT)


@pytest.mark.asyncio
async def test_a_usage_reset_after_the_lowering_keeps_the_started_plan(recorder_db):
    user_id = await _on_hold_user(recorder_db)
    window = await _modify(recorder_db, user_id, UserModify(data_limit=USED // 2))
    limited = await _stored(recorder_db, user_id)

    async with recorder_db() as session:
        await reset_user_data_usage(session, await get_user_by_id(session, user_id))

    stored = await _stored(recorder_db, user_id)
    assert (stored.status, stored.expire, stored.on_hold_expire_duration) == (UserStatus.active, limited.expire, None)
    assert _started_inside(stored.expire, window, ON_HOLD_DURATION), stored


@pytest.mark.asyncio
async def test_the_plan_starts_with_the_on_hold_duration_the_same_request_sets(recorder_db):
    user_id = await _on_hold_user(recorder_db)

    window = await _modify(
        recorder_db, user_id, UserModify(data_limit=USED // 2, on_hold_expire_duration=NEW_ON_HOLD_DURATION)
    )

    assert _plan_of(await _stored(recorder_db, user_id), window, NEW_ON_HOLD_DURATION) == STARTED_AND_LIMITED


@pytest.mark.asyncio
async def test_an_on_hold_timeout_the_same_request_sets_is_cleared_by_the_start(recorder_db):
    user_id = await _on_hold_user(recorder_db)

    window = await _modify(
        recorder_db, user_id, UserModify(data_limit=USED // 2, on_hold_timeout=datetime.now(UTC) + timedelta(days=5))
    )

    assert _plan_of(await _stored(recorder_db, user_id), window, ON_HOLD_DURATION) == STARTED_AND_LIMITED


@pytest.mark.asyncio
async def test_putting_an_active_user_on_hold_below_its_usage_starts_the_plan(recorder_db):
    user_id = await _user(
        recorder_db,
        status=UserStatus.active,
        expire=datetime.now(UTC) + timedelta(days=10),
        on_hold_expire_duration=None,
        data_limit=DATA_LIMIT,
        used_traffic=USED,
    )

    window = await _modify(
        recorder_db,
        user_id,
        UserModify(status=UserStatus.on_hold, on_hold_expire_duration=NEW_ON_HOLD_DURATION, data_limit=USED // 2),
    )

    assert _plan_of(await _stored(recorder_db, user_id), window, NEW_ON_HOLD_DURATION) == STARTED_AND_LIMITED


@pytest.mark.asyncio
async def test_control_a_lower_limit_still_above_the_usage_keeps_the_user_on_hold(recorder_db):
    user_id = await _on_hold_user(recorder_db)
    held = await _stored(recorder_db, user_id)

    await _modify(recorder_db, user_id, UserModify(data_limit=USED + 1))

    stored = await _stored(recorder_db, user_id)
    assert (stored.status, stored.expire, stored.on_hold_expire_duration, stored.on_hold_timeout) == (
        UserStatus.on_hold,
        None,
        ON_HOLD_DURATION,
        held.on_hold_timeout,
    )


@pytest.mark.asyncio
async def test_control_an_active_user_limited_by_a_lower_limit_keeps_its_expire(recorder_db):
    expire = (datetime.now(UTC) + timedelta(days=10)).replace(microsecond=0)
    user_id = await _user(
        recorder_db,
        status=UserStatus.active,
        expire=expire,
        on_hold_expire_duration=None,
        data_limit=DATA_LIMIT,
        used_traffic=USED,
    )

    await _modify(recorder_db, user_id, UserModify(data_limit=USED // 2))

    stored = await _stored(recorder_db, user_id)
    assert (stored.status, stored.expire, stored.on_hold_expire_duration) == (UserStatus.limited, expire, None)
