from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, inspect, select, update

from app.db.crud import user as user_crud
from app.db.crud.user import get_user_by_id, modify_user, remove_user, reset_user_data_usage, update_users_status
from app.db.models import NextPlan, User, UserStatus
from app.fork.jobs import status_review
from app.jobs import record_usages, review_users
from app.models.settings import General, OnHoldTimeoutAction
from app.models.user import UserModify
from tests.test_recorder_harness import CountingNode, file_backed_database_url, recorder_database, seed_users_and_nodes

DATA_LIMIT = 1000
ON_HOLD_DURATION = 30 * 86400
BACK_ON_HOLD_DURATION = 86400
NEXT_PLAN_DURATION = 7 * 86400
CLOCK_SLACK = timedelta(seconds=2)

AdminEdit = Callable[[], Awaitable[None]]


@pytest.fixture(name="recorder_db")
async def recorder_db_fixture(monkeypatch: pytest.MonkeyPatch, tmp_path):
    async with recorder_database(monkeypatch, file_backed_database_url(tmp_path)) as session_factory:
        yield session_factory


@pytest.fixture(name="push")
def push_fixture(monkeypatch: pytest.MonkeyPatch, recorder_db) -> SimpleNamespace:
    push = SimpleNamespace(pushed=[], edit=None, before_edit=None, after_edit=None)

    async def push_then_the_admin_edits(users):
        push.pushed.extend((user.id, user.status) for user in users)
        if push.edit is None or push.edit[0] not in {user.id for user in users}:
            return
        user_id, edit = push.edit
        push.edit = None
        push.before_edit = await _stored(recorder_db, user_id)
        await edit()
        push.after_edit = await _stored(recorder_db, user_id)

    async def nothing(*_args, **_kwargs):
        return None

    monkeypatch.setattr(review_users, "sync_users", push_then_the_admin_edits)
    monkeypatch.setattr(review_users, "_notify_status_change", nothing)
    monkeypatch.setattr(review_users, "_notify_next_plan", nothing)
    monkeypatch.setattr(review_users, "GetDB", record_usages.GetDB)
    monkeypatch.setattr(status_review, "GetDB", record_usages.GetDB)
    return push


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


async def _stored(recorder_db, user_id: int) -> SimpleNamespace | None:
    async with recorder_db() as session:
        row = (
            await session.execute(
                select(
                    User.status,
                    User.used_traffic,
                    User.data_limit,
                    User.expire,
                    User.on_hold_expire_duration,
                    User.last_status_change,
                ).where(User.id == user_id)
            )
        ).one_or_none()
    if row is None:
        return None
    return SimpleNamespace(
        status=row.status,
        used_traffic=int(row.used_traffic),
        data_limit=row.data_limit,
        expire=_aware(row.expire),
        on_hold_expire_duration=row.on_hold_expire_duration,
        last_status_change=_aware(row.last_status_change),
    )


async def _users(recorder_db, count: int, **values) -> list[int]:
    _, user_ids, _ = await seed_users_and_nodes(recorder_db, user_count=count, node_count=0)
    async with recorder_db() as session:
        await session.execute(update(User).where(User.id.in_(user_ids)).values(**values))
        await session.commit()
    return user_ids


async def _user_the_next_tick_bills_over_its_limit(monkeypatch, recorder_db, held_status: UserStatus) -> int:
    _, (user_id,), (node_id,) = await seed_users_and_nodes(recorder_db, user_count=1, node_count=1)
    async with recorder_db() as session:
        await session.execute(
            update(User)
            .where(User.id == user_id)
            .values(
                status=held_status,
                expire=None,
                on_hold_expire_duration=ON_HOLD_DURATION if held_status == UserStatus.on_hold else None,
                data_limit=DATA_LIMIT,
                used_traffic=DATA_LIMIT - 100,
            )
        )
        await session.commit()
    node = CountingNode(node_id, {user_id: 200})
    monkeypatch.setattr(record_usages.node_manager, "get_healthy_nodes", AsyncMock(return_value=[(node_id, node)]))
    return user_id


def _admin_resets_usage(recorder_db, user_id: int) -> tuple[int, AdminEdit]:
    async def edit():
        async with recorder_db() as session:
            await reset_user_data_usage(session, await get_user_by_id(session, user_id))

    return user_id, edit


def _admin_modifies(recorder_db, user_id: int, modify: UserModify) -> tuple[int, AdminEdit]:
    async def edit():
        async with recorder_db() as session:
            await modify_user(session, await get_user_by_id(session, user_id), modify)

    return user_id, edit


def _admin_deletes(recorder_db, user_id: int) -> tuple[int, AdminEdit]:
    async def edit():
        async with recorder_db() as session:
            await remove_user(session, await get_user_by_id(session, user_id))

    return user_id, edit


@pytest.mark.asyncio
@pytest.mark.parametrize("held_status", [UserStatus.active, UserStatus.on_hold])
async def test_an_admin_usage_reset_during_the_tick_limit_push_is_kept(
    monkeypatch: pytest.MonkeyPatch, recorder_db, push, held_status
):
    user_id = await _user_the_next_tick_bills_over_its_limit(monkeypatch, recorder_db, held_status)
    push.edit = _admin_resets_usage(recorder_db, user_id)

    await record_usages._record_user_usages_impl()

    assert (push.before_edit.status, push.before_edit.used_traffic) == (UserStatus.limited, DATA_LIMIT + 100)
    assert (push.after_edit.status, push.after_edit.used_traffic) == (UserStatus.active, 0)
    assert push.after_edit.expire == push.before_edit.expire
    assert await _stored(recorder_db, user_id) == push.after_edit
    assert push.pushed == [(user_id, UserStatus.limited)]


@pytest.mark.asyncio
async def test_an_admin_usage_reset_during_the_push_of_a_renewal_whose_next_plan_vanished_is_kept(
    monkeypatch: pytest.MonkeyPatch, recorder_db, push
):
    user_id = await _user_the_next_tick_bills_over_its_limit(monkeypatch, recorder_db, UserStatus.active)
    async with recorder_db() as session:
        session.add(
            NextPlan(
                user_id=user_id,
                user_template_id=None,
                data_limit=5 * DATA_LIMIT,
                expire=NEXT_PLAN_DURATION,
                add_remaining_traffic=False,
            )
        )
        await session.commit()
    real_refresh = user_crud.refresh_user_state_for_update
    removed: list[int] = []

    async def refresh_then_the_next_plan_is_removed(db, db_user, *args, **kwargs):
        found = await real_refresh(db, db_user, *args, **kwargs)
        if db_user.id == user_id and not removed:
            await db.execute(delete(NextPlan).where(NextPlan.user_id == user_id))
            removed.append(user_id)
        return found

    monkeypatch.setattr(user_crud, "refresh_user_state_for_update", refresh_then_the_next_plan_is_removed)
    push.edit = _admin_resets_usage(recorder_db, user_id)

    await record_usages._record_user_usages_impl()

    assert removed == [user_id]
    assert (push.before_edit.status, push.before_edit.used_traffic) == (UserStatus.limited, DATA_LIMIT + 100)
    assert (push.after_edit.status, push.after_edit.used_traffic) == (UserStatus.active, 0)
    assert await _stored(recorder_db, user_id) == push.after_edit
    assert push.pushed == [(user_id, UserStatus.limited)]


@pytest.mark.asyncio
@pytest.mark.parametrize("held_status", [UserStatus.active, UserStatus.on_hold])
async def test_an_admin_putting_the_user_back_on_hold_right_after_the_tick_limit_commit_is_kept(
    monkeypatch: pytest.MonkeyPatch, recorder_db, push, held_status
):
    user_id = await _user_the_next_tick_bills_over_its_limit(monkeypatch, recorder_db, held_status)
    real_update = review_users.update_users_status
    _, put_back_on_hold = _admin_modifies(
        recorder_db,
        user_id,
        UserModify(status=UserStatus.on_hold, on_hold_expire_duration=BACK_ON_HOLD_DURATION),
    )
    seen = SimpleNamespace(window=[], limited=None, back_on_hold=None)

    async def limit_then_the_admin_puts_the_user_back_on_hold(db, users, status):
        seen.window.append(datetime.now(UTC))
        updated = await real_update(db, users, status)
        seen.window.append(datetime.now(UTC))
        if status == UserStatus.limited and seen.limited is None:
            seen.limited = await _stored(recorder_db, user_id)
            await put_back_on_hold()
            seen.back_on_hold = await _stored(recorder_db, user_id)
        return updated

    monkeypatch.setattr(review_users, "update_users_status", limit_then_the_admin_puts_the_user_back_on_hold)

    await record_usages._record_user_usages_impl()

    assert seen.limited.status == UserStatus.limited
    if held_status == UserStatus.on_hold:
        assert seen.limited.on_hold_expire_duration is None
        assert seen.limited.expire is not None
        started = seen.limited.expire - timedelta(seconds=ON_HOLD_DURATION)
        assert seen.window[0] - CLOCK_SLACK <= started <= seen.window[-1] + CLOCK_SLACK, (seen.window, started)
    else:
        assert (seen.limited.expire, seen.limited.on_hold_expire_duration) == (None, None)
    assert (seen.back_on_hold.status, seen.back_on_hold.expire, seen.back_on_hold.on_hold_expire_duration) == (
        UserStatus.on_hold,
        None,
        BACK_ON_HOLD_DURATION,
    )
    assert await _stored(recorder_db, user_id) == seen.back_on_hold
    assert push.pushed == [(user_id, UserStatus.limited)]

    async with recorder_db() as session:
        await modify_user(session, await get_user_by_id(session, user_id), UserModify(data_limit=10 * DATA_LIMIT))

    raised = await _stored(recorder_db, user_id)
    assert (raised.status, raised.expire, raised.on_hold_expire_duration) == (
        UserStatus.on_hold,
        None,
        BACK_ON_HOLD_DURATION,
    )


@pytest.mark.asyncio
async def test_an_admin_delete_during_the_tick_limit_push_keeps_the_next_plan_renewal_of_the_batch(
    monkeypatch: pytest.MonkeyPatch, recorder_db, push, caplog
):
    _, (deleted_id, planned_id), (node_id,) = await seed_users_and_nodes(recorder_db, user_count=2, node_count=1)
    async with recorder_db() as session:
        await session.execute(
            update(User)
            .where(User.id.in_([deleted_id, planned_id]))
            .values(status=UserStatus.active, expire=None, data_limit=DATA_LIMIT, used_traffic=DATA_LIMIT - 100)
        )
        session.add(
            NextPlan(
                user_id=planned_id,
                user_template_id=None,
                data_limit=5 * DATA_LIMIT,
                expire=NEXT_PLAN_DURATION,
                add_remaining_traffic=False,
            )
        )
        await session.commit()
    node = CountingNode(node_id, {deleted_id: 200, planned_id: 200})
    monkeypatch.setattr(record_usages.node_manager, "get_healthy_nodes", AsyncMock(return_value=[(node_id, node)]))
    push.edit = _admin_deletes(recorder_db, deleted_id)
    caplog.set_level(logging.ERROR)

    await record_usages._record_user_usages_impl()

    assert (push.before_edit.status, push.before_edit.used_traffic) == (UserStatus.limited, DATA_LIMIT + 100)
    assert push.after_edit is None
    assert await _stored(recorder_db, deleted_id) is None
    planned = await _stored(recorder_db, planned_id)
    assert (planned.status, planned.used_traffic, planned.data_limit) == (UserStatus.active, 0, 5 * DATA_LIMIT)
    assert push.pushed == [(deleted_id, UserStatus.limited), (planned_id, UserStatus.active)]
    assert [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR] == []


@pytest.mark.asyncio
async def test_an_admin_usage_reset_during_the_review_limit_push_is_kept(recorder_db, push):
    (user_id,) = await _users(
        recorder_db, 1, status=UserStatus.active, data_limit=DATA_LIMIT, used_traffic=DATA_LIMIT + 100
    )
    push.edit = _admin_resets_usage(recorder_db, user_id)

    await review_users.limit_users_job()

    assert (push.before_edit.status, push.before_edit.used_traffic) == (UserStatus.limited, DATA_LIMIT + 100)
    assert (push.after_edit.status, push.after_edit.used_traffic) == (UserStatus.active, 0)
    assert await _stored(recorder_db, user_id) == push.after_edit
    assert push.pushed == [(user_id, UserStatus.limited)]


@pytest.mark.asyncio
async def test_an_admin_data_limit_raise_during_the_review_limit_push_is_kept(recorder_db, push):
    (user_id,) = await _users(
        recorder_db, 1, status=UserStatus.active, data_limit=DATA_LIMIT, used_traffic=DATA_LIMIT + 100
    )
    push.edit = _admin_modifies(recorder_db, user_id, UserModify(data_limit=10 * DATA_LIMIT))

    await review_users.limit_users_job()

    assert push.before_edit.status == UserStatus.limited
    assert (push.after_edit.status, push.after_edit.data_limit) == (UserStatus.active, 10 * DATA_LIMIT)
    assert await _stored(recorder_db, user_id) == push.after_edit
    assert push.pushed == [(user_id, UserStatus.limited)]


@pytest.mark.asyncio
async def test_an_admin_renewal_during_the_expire_push_is_kept(recorder_db, push):
    (user_id,) = await _users(
        recorder_db, 1, status=UserStatus.active, expire=datetime.now(UTC) - timedelta(hours=1), data_limit=None
    )
    renewed_until = (datetime.now(UTC) + timedelta(days=30)).replace(microsecond=0)
    push.edit = _admin_modifies(recorder_db, user_id, UserModify(expire=renewed_until))

    await review_users.expire_users_job()

    assert push.before_edit.status == UserStatus.expired
    assert (push.after_edit.status, push.after_edit.expire) == (UserStatus.active, renewed_until)
    assert await _stored(recorder_db, user_id) == push.after_edit
    assert push.pushed == [(user_id, UserStatus.expired)]


@pytest.mark.asyncio
async def test_an_admin_enable_during_the_first_on_hold_timeout_batch_push_survives_the_next_batch(
    monkeypatch: pytest.MonkeyPatch, recorder_db, push
):
    first, second = await _users(
        recorder_db,
        2,
        status=UserStatus.on_hold,
        expire=None,
        on_hold_expire_duration=ON_HOLD_DURATION,
        on_hold_timeout=datetime.now(UTC) - timedelta(hours=1),
        online_at=None,
        data_limit=DATA_LIMIT,
        used_traffic=0,
    )
    monkeypatch.setattr(
        review_users,
        "general_settings",
        AsyncMock(return_value=General(on_hold_timeout_action=OnHoldTimeoutAction.disable)),
    )
    real_batches = status_review._batches
    monkeypatch.setattr(status_review, "_batches", lambda user_ids, size=1: real_batches(user_ids, 1))
    push.edit = _admin_modifies(recorder_db, first, UserModify(status=UserStatus.active))

    await review_users.on_hold_to_active_users_job()

    assert push.before_edit.status == UserStatus.disabled
    assert push.after_edit.status == UserStatus.on_hold
    assert await _stored(recorder_db, first) == push.after_edit
    assert (await _stored(recorder_db, second)).status == UserStatus.disabled
    assert push.pushed == [(first, UserStatus.disabled), (second, UserStatus.disabled)]


@pytest.mark.asyncio
async def test_update_users_status_leaves_nothing_for_a_later_commit_to_write(recorder_db):
    (user_id,) = await _users(recorder_db, 1, status=UserStatus.active)

    async with recorder_db() as session:
        user = await get_user_by_id(session, user_id)
        await update_users_status(session, [user], UserStatus.limited)

        assert user.status == UserStatus.limited
        assert user.last_status_change is not None
        assert not inspect(user).modified
        assert user not in session.dirty
