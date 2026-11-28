from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from app.db.crud.user import get_user_by_id, reset_user_data_usage
from app.db.models import User, UserStatus
from app.fork.jobs import status_review
from app.jobs import record_usages, review_users
from app.models.settings import General, OnHoldTimeoutAction
from tests.test_recorder_harness import CountingNode, file_backed_database_url, recorder_database, seed_users_and_nodes

DURATION = 30 * 86400
DATA_LIMIT = 1000
BOUND = 60
CLOCK_SLACK = timedelta(seconds=2)
SECOND_ACTOR_DELAY = 3.0


@pytest.fixture(name="recorder_db")
async def recorder_db_fixture(monkeypatch: pytest.MonkeyPatch, tmp_path):
    async with recorder_database(monkeypatch, file_backed_database_url(tmp_path)) as session_factory:
        yield session_factory


@pytest.fixture(name="actors")
def actors_fixture(monkeypatch: pytest.MonkeyPatch, recorder_db) -> SimpleNamespace:
    actors = SimpleNamespace(pushed=[], status_changes=[])

    async def record_push(users):
        actors.pushed.extend((user.id, user.status) for user in users)

    async def record_status_change(db_user, status):
        actors.status_changes.append((db_user.id, status))

    async def nothing(*_args, **_kwargs):
        return None

    monkeypatch.setattr(review_users, "sync_users", record_push)
    monkeypatch.setattr(review_users, "_notify_status_change", record_status_change)
    monkeypatch.setattr(review_users, "_notify_next_plan", nothing)
    monkeypatch.setattr(review_users, "sync_remove_user_awaited", nothing)
    monkeypatch.setattr(status_review, "sync_remove_users", nothing)
    monkeypatch.setattr(review_users, "GetDB", record_usages.GetDB)
    monkeypatch.setattr(status_review, "GetDB", record_usages.GetDB)
    return actors


def _needs_row_locks() -> None:
    if record_usages.engine.dialect.name == "sqlite":
        pytest.skip("row locks need a server database")


async def _on_hold_user_that_came_online(monkeypatch: pytest.MonkeyPatch, recorder_db) -> tuple[int, CountingNode]:
    _, (user_id,), (node_id,) = await seed_users_and_nodes(recorder_db, user_count=1, node_count=1)
    async with recorder_db() as session:
        await session.execute(
            update(User)
            .where(User.id == user_id)
            .values(
                status=UserStatus.on_hold,
                expire=None,
                on_hold_expire_duration=DURATION,
                on_hold_timeout=datetime.now(UTC) + timedelta(days=3),
                online_at=datetime.now(UTC),
                data_limit=DATA_LIMIT,
                used_traffic=DATA_LIMIT - 100,
            )
        )
        await session.commit()
    node = CountingNode(node_id, {user_id: 200})
    monkeypatch.setattr(record_usages.node_manager, "get_healthy_nodes", AsyncMock(return_value=[(node.node_id, node)]))
    return user_id, node


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


async def _stored(recorder_db, user_id: int) -> SimpleNamespace:
    async with recorder_db() as session:
        row = (
            await session.execute(
                select(User.status, User.expire, User.on_hold_expire_duration, User.on_hold_timeout).where(
                    User.id == user_id
                )
            )
        ).one()
    return SimpleNamespace(
        status=row.status,
        expire=_aware(row.expire),
        on_hold_expire_duration=row.on_hold_expire_duration,
        on_hold_timeout=row.on_hold_timeout,
    )


def _outcome(stored: SimpleNamespace, window: list[datetime]) -> dict:
    started = None if stored.expire is None else stored.expire - timedelta(seconds=DURATION)
    return {
        "status": stored.status,
        "plan started inside the window of the actor that won": started is not None
        and window[0] - CLOCK_SLACK <= started <= window[-1] + CLOCK_SLACK,
        "on_hold_expire_duration": stored.on_hold_expire_duration,
        "on_hold_timeout": stored.on_hold_timeout,
    }


STARTED_ONCE_AND_LIMITED = {
    "status": UserStatus.limited,
    "plan started inside the window of the actor that won": True,
    "on_hold_expire_duration": None,
    "on_hold_timeout": None,
}


async def _a_reset_reactivates_with_the_same_expire(recorder_db, user_id: int, expire: datetime) -> None:
    async with recorder_db() as session:
        await reset_user_data_usage(session, await get_user_by_id(session, user_id))
    stored = await _stored(recorder_db, user_id)
    assert (stored.status, stored.expire) == (UserStatus.active, expire)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", list(OnHoldTimeoutAction))
async def test_an_on_hold_job_that_read_the_user_before_the_tick_limited_it_leaves_one_plan_start(
    monkeypatch: pytest.MonkeyPatch, recorder_db, actors, action
):
    monkeypatch.setattr(
        review_users, "general_settings", AsyncMock(return_value=General(on_hold_timeout_action=action))
    )
    user_id, _ = await _on_hold_user_that_came_online(monkeypatch, recorder_db)
    real_candidates = review_users.get_on_hold_to_active_users
    window: list[datetime] = []

    async def read_then_the_tick_limits_the_user(db):
        stale = await real_candidates(db)
        assert [user.id for user in stale] == [user_id]
        window.append(datetime.now(UTC))
        await record_usages._record_user_usages_impl()
        window.append(datetime.now(UTC))
        return stale

    monkeypatch.setattr(review_users, "get_on_hold_to_active_users", read_then_the_tick_limits_the_user)

    await asyncio.wait_for(review_users.on_hold_to_active_users_job(), BOUND)

    stored = await _stored(recorder_db, user_id)
    assert _outcome(stored, window) == STARTED_ONCE_AND_LIMITED
    assert actors.pushed == [(user_id, UserStatus.limited)]
    assert actors.status_changes == [(user_id, UserStatus.limited)]
    await _a_reset_reactivates_with_the_same_expire(recorder_db, user_id, stored.expire)


@pytest.mark.asyncio
async def test_an_on_hold_job_waiting_behind_the_tick_limit_lock_leaves_one_plan_start(
    monkeypatch: pytest.MonkeyPatch, recorder_db, actors
):
    _needs_row_locks()
    user_id, _ = await _on_hold_user_that_came_online(monkeypatch, recorder_db)
    tick_holds_the_row = asyncio.Event()
    release_the_tick = asyncio.Event()
    job_reached_the_lock = asyncio.Event()
    real_update = review_users.update_users_status
    real_lock = status_review.lock_users_matching

    async def limit_once_the_job_waits(db, users, status):
        if status == UserStatus.limited and not tick_holds_the_row.is_set():
            tick_holds_the_row.set()
            await release_the_tick.wait()
        return await real_update(db, users, status)

    async def traced_lock(db, user_ids, predicates):
        job_reached_the_lock.set()
        return await real_lock(db, user_ids, predicates)

    monkeypatch.setattr(review_users, "update_users_status", limit_once_the_job_waits)
    monkeypatch.setattr(status_review, "lock_users_matching", traced_lock)

    window = [datetime.now(UTC)]
    tasks = [asyncio.create_task(record_usages._record_user_usages_impl())]
    job_waited = False
    try:
        await asyncio.wait_for(tick_holds_the_row.wait(), BOUND)
        tasks.append(asyncio.create_task(review_users.on_hold_to_active_users_job()))
        await asyncio.wait_for(job_reached_the_lock.wait(), BOUND)
        await asyncio.sleep(1.0)
        job_waited = not tasks[1].done()
    finally:
        release_the_tick.set()
        outcomes = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), BOUND)
    window.append(datetime.now(UTC))

    assert [repr(outcome) for outcome in outcomes if isinstance(outcome, BaseException)] == []
    assert job_waited
    stored = await _stored(recorder_db, user_id)
    assert _outcome(stored, window) == STARTED_ONCE_AND_LIMITED
    assert actors.pushed == [(user_id, UserStatus.limited)]
    assert actors.status_changes == [(user_id, UserStatus.limited)]
    await _a_reset_reactivates_with_the_same_expire(recorder_db, user_id, stored.expire)


@pytest.mark.asyncio
async def test_control_an_on_hold_job_starting_between_the_billing_and_the_limit_is_not_started_again(
    monkeypatch: pytest.MonkeyPatch, recorder_db, actors
):
    user_id, _ = await _on_hold_user_that_came_online(monkeypatch, recorder_db)
    real_enforce = record_usages.enforce_user_limits_now
    window: list[datetime] = []
    started: list[datetime | None] = []

    async def the_job_starts_the_plan_then_the_tick_limits(user_ids):
        window.append(datetime.now(UTC))
        await review_users.on_hold_to_active_users_job()
        window.append(datetime.now(UTC))
        started.append((await _stored(recorder_db, user_id)).expire)
        await asyncio.sleep(SECOND_ACTOR_DELAY)
        await real_enforce(user_ids)

    monkeypatch.setattr(record_usages, "enforce_user_limits_now", the_job_starts_the_plan_then_the_tick_limits)

    await asyncio.wait_for(record_usages._record_user_usages_impl(), BOUND)

    stored = await _stored(recorder_db, user_id)
    assert _outcome(stored, window) == STARTED_ONCE_AND_LIMITED
    assert stored.expire == started[0]
    assert actors.pushed == [(user_id, UserStatus.active), (user_id, UserStatus.limited)]
    assert actors.status_changes == [(user_id, UserStatus.active), (user_id, UserStatus.limited)]
    await _a_reset_reactivates_with_the_same_expire(recorder_db, user_id, stored.expire)


@pytest.mark.asyncio
async def test_control_a_tick_and_a_review_job_behind_the_on_hold_start_lock_neither_start_the_plan_again(
    monkeypatch: pytest.MonkeyPatch, recorder_db, actors
):
    _needs_row_locks()
    user_id, node = await _on_hold_user_that_came_online(monkeypatch, recorder_db)
    job_holds_the_row = asyncio.Event()
    release_the_job = asyncio.Event()
    tick_billed = asyncio.Event()
    review_done = asyncio.Event()
    real_start = status_review.start_users_expire
    real_enforce = record_usages.enforce_user_limits_now
    window: list[datetime] = []

    async def start_once_the_tick_waits(db, users):
        job_holds_the_row.set()
        await release_the_job.wait()
        window.append(datetime.now(UTC))
        started_users = await real_start(db, users)
        window.append(datetime.now(UTC))
        return started_users

    async def enforce_after_the_review_job(user_ids):
        tick_billed.set()
        await review_done.wait()
        await real_enforce(user_ids)

    monkeypatch.setattr(status_review, "start_users_expire", start_once_the_tick_waits)
    monkeypatch.setattr(record_usages, "enforce_user_limits_now", enforce_after_the_review_job)

    tasks = [asyncio.create_task(review_users.on_hold_to_active_users_job())]
    tick_waited = False
    started = None
    try:
        await asyncio.wait_for(job_holds_the_row.wait(), BOUND)
        tasks.append(asyncio.create_task(record_usages._record_user_usages_impl()))
        await asyncio.wait_for(node.read_issued.wait(), BOUND)
        await asyncio.sleep(1.0)
        tick_waited = not tasks[1].done()
        release_the_job.set()
        await asyncio.wait_for(tick_billed.wait(), BOUND)
        started = (await _stored(recorder_db, user_id)).expire
        await asyncio.sleep(SECOND_ACTOR_DELAY)
        await asyncio.wait_for(review_users.limit_users_job(), BOUND)
    finally:
        release_the_job.set()
        review_done.set()
        outcomes = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), BOUND)

    assert [repr(outcome) for outcome in outcomes if isinstance(outcome, BaseException)] == []
    assert tick_waited
    stored = await _stored(recorder_db, user_id)
    assert _outcome(stored, window) == STARTED_ONCE_AND_LIMITED
    assert stored.expire == started
    assert actors.pushed == [(user_id, UserStatus.active), (user_id, UserStatus.limited)]
    assert actors.status_changes == [(user_id, UserStatus.active), (user_id, UserStatus.limited)]
    await _a_reset_reactivates_with_the_same_expire(recorder_db, user_id, stored.expire)
