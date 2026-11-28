from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.exc import OperationalError

from app import notification
from app.db.crud import user as user_crud
from app.db.crud.user import bulk_reset_user_data_usage, get_user_by_id, modify_user, reset_user_data_usage
from app.db.models import NextPlan, User, UserStatus
from app.fork.jobs import status_review
from app.jobs import record_usages, review_users
from app.models.user import UserModify
from app.operation.user import UserOperation
from tests.test_recorder_harness import (  # noqa: F401
    CountingNode,
    recorder_db_fixture,
    seed_users_and_nodes,
    statement_faults_fixture,
)

THIRTY_DAYS = 30 * 86400
NEXT_PLAN_DURATION = 7 * 86400
CLOCK_SLACK = timedelta(seconds=2)


class _Deadlock(Exception):
    args = (1213, "Deadlock found when trying to get lock; try restarting transaction")


def _is_limit_write(statement: str) -> bool:
    normalized = " ".join(statement.upper().split())
    return normalized.startswith("UPDATE USERS SET STATUS=") and "LAST_STATUS_CHANGE=" in normalized


@pytest.fixture(name="events")
def events_fixture(monkeypatch: pytest.MonkeyPatch, recorder_db) -> SimpleNamespace:
    events = SimpleNamespace(pushed=[], notified=[], next_plan=[])

    async def record_push(users):
        events.pushed.extend((user.id, user.status) for user in users)

    async def record_next_plan(db_user):
        events.next_plan.append(db_user.id)

    status_change = AsyncMock()
    events.status_change = status_change
    monkeypatch.setattr(review_users, "sync_users", record_push)
    monkeypatch.setattr(review_users, "_notify_next_plan", record_next_plan)
    monkeypatch.setattr(notification, "user_status_change", status_change)
    monkeypatch.setattr(UserOperation, "generate_subscription_url", staticmethod(AsyncMock(return_value="")))
    monkeypatch.setattr(status_review, "GetDB", record_usages.GetDB)
    monkeypatch.setattr(status_review, "_postponed_renewals", {}, raising=False)
    return events


def _notified(events: SimpleNamespace) -> list[tuple]:
    return [
        (call.args[0].id, call.args[0].status, call.args[0].on_hold_expire_duration)
        for call in events.status_change.call_args_list
    ]


def _notified_expires(events: SimpleNamespace) -> list[datetime | None]:
    return [_aware(call.args[0].expire) for call in events.status_change.call_args_list]


async def _set_user(session_factory, user_id: int, **values) -> None:
    async with session_factory() as session:
        await session.execute(update(User).where(User.id == user_id).values(**values))
        await session.commit()


async def _stored(session_factory, user_id: int) -> SimpleNamespace:
    async with session_factory() as session:
        row = (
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
    return SimpleNamespace(
        status=row.status,
        expire=_aware(row.expire),
        on_hold_expire_duration=row.on_hold_expire_duration,
        on_hold_timeout=row.on_hold_timeout,
        data_limit=row.data_limit,
        used_traffic=int(row.used_traffic),
    )


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def _started_inside(expire: datetime | None, window: list[datetime], duration: int) -> bool:
    expire = _aware(expire)
    if expire is None:
        return False
    started = expire - timedelta(seconds=duration)
    return window[0] - CLOCK_SLACK <= started <= window[-1] + CLOCK_SLACK


def _plan_of(stored: SimpleNamespace, window: list[datetime]) -> dict:
    return {
        "status": stored.status,
        "expire is the limit time plus the on-hold duration": _started_inside(stored.expire, window, THIRTY_DAYS),
        "on_hold_expire_duration": stored.on_hold_expire_duration,
        "on_hold_timeout": stored.on_hold_timeout,
    }


STARTED_AND_LIMITED = {
    "status": UserStatus.limited,
    "expire is the limit time plus the on-hold duration": True,
    "on_hold_expire_duration": None,
    "on_hold_timeout": None,
}


async def _on_hold_user(recorder_db, *, used_traffic: int) -> tuple[int, int]:
    _, (user_id,), (node_id,) = await seed_users_and_nodes(recorder_db, user_count=1, node_count=1)
    await _set_user(
        recorder_db,
        user_id,
        status=UserStatus.on_hold,
        expire=None,
        on_hold_expire_duration=THIRTY_DAYS,
        on_hold_timeout=datetime.now(UTC) + timedelta(days=3),
        data_limit=1000,
        used_traffic=used_traffic,
    )
    return user_id, node_id


def _serve(monkeypatch: pytest.MonkeyPatch, node: CountingNode) -> None:
    monkeypatch.setattr(record_usages.node_manager, "get_healthy_nodes", AsyncMock(return_value=[(node.node_id, node)]))


async def _tick(window: list[datetime]) -> None:
    window.append(datetime.now(UTC))
    await record_usages._record_user_usages_impl()
    window.append(datetime.now(UTC))


async def _on_hold_user_billed_over_its_limit(monkeypatch, recorder_db, window: list[datetime]) -> int:
    user_id, node_id = await _on_hold_user(recorder_db, used_traffic=900)
    _serve(monkeypatch, CountingNode(node_id, {user_id: 200}))
    await _tick(window)
    return user_id


@pytest.mark.asyncio
async def test_the_usage_tick_starts_the_plan_of_the_on_hold_user_it_limits(
    monkeypatch: pytest.MonkeyPatch, recorder_db, events
):
    window: list[datetime] = []
    user_id = await _on_hold_user_billed_over_its_limit(monkeypatch, recorder_db, window)

    stored = await _stored(recorder_db, user_id)
    assert _plan_of(stored, window) == STARTED_AND_LIMITED
    assert events.pushed == [(user_id, UserStatus.limited)]
    assert _notified(events) == [(user_id, UserStatus.limited, None)]
    (notified_expire,) = _notified_expires(events)
    assert notified_expire is not None and abs(notified_expire - stored.expire) <= timedelta(seconds=1), (
        notified_expire,
        stored.expire,
    )


@pytest.mark.asyncio
async def test_a_usage_reset_after_the_tick_keeps_the_started_plan(
    monkeypatch: pytest.MonkeyPatch, recorder_db, events
):
    window: list[datetime] = []
    user_id = await _on_hold_user_billed_over_its_limit(monkeypatch, recorder_db, window)
    limited = await _stored(recorder_db, user_id)

    async with recorder_db() as session:
        await reset_user_data_usage(session, await get_user_by_id(session, user_id))

    stored = await _stored(recorder_db, user_id)
    assert (stored.status, stored.expire, stored.used_traffic) == (UserStatus.active, limited.expire, 0)
    assert _started_inside(stored.expire, window, THIRTY_DAYS), stored


@pytest.mark.asyncio
async def test_the_periodic_reset_after_the_tick_keeps_the_started_plan(
    monkeypatch: pytest.MonkeyPatch, recorder_db, events
):
    window: list[datetime] = []
    user_id = await _on_hold_user_billed_over_its_limit(monkeypatch, recorder_db, window)
    limited = await _stored(recorder_db, user_id)

    async with recorder_db() as session:
        await bulk_reset_user_data_usage(session, [await get_user_by_id(session, user_id)])

    stored = await _stored(recorder_db, user_id)
    assert (stored.status, stored.expire, stored.used_traffic) == (UserStatus.active, limited.expire, 0)
    assert _started_inside(stored.expire, window, THIRTY_DAYS), stored


@pytest.mark.asyncio
async def test_raising_the_data_limit_after_the_tick_keeps_the_started_plan(
    monkeypatch: pytest.MonkeyPatch, recorder_db, events
):
    window: list[datetime] = []
    user_id = await _on_hold_user_billed_over_its_limit(monkeypatch, recorder_db, window)
    limited = await _stored(recorder_db, user_id)

    async with recorder_db() as session:
        await modify_user(session, await get_user_by_id(session, user_id), UserModify(data_limit=10_000))

    stored = await _stored(recorder_db, user_id)
    assert (stored.status, stored.expire, stored.data_limit) == (UserStatus.active, limited.expire, 10_000)
    assert _started_inside(stored.expire, window, THIRTY_DAYS), stored


@pytest.mark.asyncio
async def test_a_failed_limit_write_takes_the_plan_start_back_with_it(
    monkeypatch: pytest.MonkeyPatch, recorder_db, events, statement_faults
):
    user_id, node_id = await _on_hold_user(recorder_db, used_traffic=900)
    node = CountingNode(node_id, {user_id: 200})
    _serve(monkeypatch, node)
    held = await _stored(recorder_db, user_id)
    faults = statement_faults(_is_limit_write, OperationalError("UPDATE users", {}, _Deadlock()), {1})

    await record_usages._record_user_usages_impl()

    stored = await _stored(recorder_db, user_id)
    assert faults.matched == 1
    assert (stored.status, stored.expire, stored.on_hold_expire_duration, stored.on_hold_timeout) == (
        UserStatus.on_hold,
        None,
        THIRTY_DAYS,
        held.on_hold_timeout,
    )
    assert events.pushed == []

    node.add(user_id, 10)
    window: list[datetime] = []
    await _tick(window)

    assert _plan_of(await _stored(recorder_db, user_id), window) == STARTED_AND_LIMITED
    assert events.pushed == [(user_id, UserStatus.limited)]


async def _on_hold_user_with_a_next_plan(monkeypatch, recorder_db) -> int:
    user_id, node_id = await _on_hold_user(recorder_db, used_traffic=900)
    async with recorder_db() as session:
        session.add(
            NextPlan(
                user_id=user_id,
                user_template_id=None,
                data_limit=5000,
                expire=NEXT_PLAN_DURATION,
                add_remaining_traffic=False,
            )
        )
        await session.commit()
    _serve(monkeypatch, CountingNode(node_id, {user_id: 200}))
    return user_id


async def _remove_next_plan(recorder_db, user_id: int) -> None:
    async with recorder_db() as session:
        await session.execute(delete(NextPlan).where(NextPlan.user_id == user_id))
        await session.commit()


@pytest.mark.asyncio
async def test_a_next_plan_removed_before_the_renewal_lock_still_starts_the_on_hold_plan(
    monkeypatch: pytest.MonkeyPatch, recorder_db, events
):
    user_id = await _on_hold_user_with_a_next_plan(monkeypatch, recorder_db)
    real_acquire = status_review.acquire_proxy_secrets_lock
    removed: list[int] = []

    async def remove_the_plan_then_acquire(db):
        if not removed:
            await _remove_next_plan(recorder_db, user_id)
            removed.append(user_id)
        await real_acquire(db)

    monkeypatch.setattr(status_review, "acquire_proxy_secrets_lock", remove_the_plan_then_acquire)
    window: list[datetime] = []

    await _tick(window)

    assert removed == [user_id]
    assert _plan_of(await _stored(recorder_db, user_id), window) == STARTED_AND_LIMITED
    assert events.next_plan == []
    assert events.pushed == [(user_id, UserStatus.limited)]


@pytest.mark.asyncio
async def test_a_next_plan_that_vanishes_inside_the_renewal_still_starts_the_on_hold_plan(
    monkeypatch: pytest.MonkeyPatch, recorder_db, events
):
    user_id = await _on_hold_user_with_a_next_plan(monkeypatch, recorder_db)
    real_refresh = user_crud.refresh_user_state_for_update
    removed: list[int] = []

    async def refresh_then_the_plan_is_removed(db, db_user, *args, **kwargs):
        found = await real_refresh(db, db_user, *args, **kwargs)
        if db_user.id == user_id and not removed:
            await _remove_next_plan(recorder_db, user_id)
            removed.append(user_id)
        return found

    monkeypatch.setattr(user_crud, "refresh_user_state_for_update", refresh_then_the_plan_is_removed)
    window: list[datetime] = []

    await _tick(window)

    assert removed == [user_id]
    assert _plan_of(await _stored(recorder_db, user_id), window) == STARTED_AND_LIMITED
    assert events.next_plan == []
    assert events.pushed == [(user_id, UserStatus.limited)]


@pytest.mark.asyncio
async def test_control_an_on_hold_user_with_a_next_plan_gets_the_next_plan_and_no_on_hold_start(
    monkeypatch: pytest.MonkeyPatch, recorder_db, events
):
    user_id = await _on_hold_user_with_a_next_plan(monkeypatch, recorder_db)
    window: list[datetime] = []

    await _tick(window)

    stored = await _stored(recorder_db, user_id)
    assert (stored.status, stored.data_limit, stored.used_traffic) == (UserStatus.active, 5000, 0)
    assert (stored.on_hold_expire_duration, stored.on_hold_timeout) == (None, None)
    assert _started_inside(stored.expire, window, NEXT_PLAN_DURATION), stored
    assert events.next_plan == [user_id]
    assert events.pushed == [(user_id, UserStatus.active)]
    assert _notified(events) == []


@pytest.mark.asyncio
async def test_control_the_on_hold_job_starting_the_plan_first_leaves_one_start_for_the_tick_to_limit(
    monkeypatch: pytest.MonkeyPatch, recorder_db, events
):
    user_id, node_id = await _on_hold_user(recorder_db, used_traffic=0)
    node = CountingNode(node_id, {user_id: 100})
    _serve(monkeypatch, node)
    await record_usages._record_user_usages_impl()
    window = [datetime.now(UTC)]
    await status_review.start_on_hold_users_under_lock([user_id])
    window.append(datetime.now(UTC))
    started = await _stored(recorder_db, user_id)
    node.add(user_id, 1000)

    await record_usages._record_user_usages_impl()

    stored = await _stored(recorder_db, user_id)
    assert (stored.status, stored.expire) == (UserStatus.limited, started.expire)
    assert _plan_of(stored, window) == STARTED_AND_LIMITED

    async with recorder_db() as session:
        await reset_user_data_usage(session, await get_user_by_id(session, user_id))

    stored = await _stored(recorder_db, user_id)
    assert (stored.status, stored.expire) == (UserStatus.active, started.expire)
