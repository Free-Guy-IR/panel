from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from app.db.crud import user as user_crud
from app.db.crud.user import get_user_by_id, modify_user
from app.db.models import User, UserStatus
from app.fork.jobs import status_review
from app.jobs import record_usages, review_users
from app.models.user import UserModify
from tests.test_recorder_harness import CountingNode, file_backed_database_url, recorder_database, seed_users_and_nodes

DURATION = 30 * 86400
DATA_LIMIT = 1000
LOWERED = 500
BOUND = 60
CLOCK_SLACK = timedelta(seconds=2)
SECOND_ACTOR_DELAY = 3.0


@pytest.fixture(name="recorder_db")
async def recorder_db_fixture(monkeypatch: pytest.MonkeyPatch, tmp_path):
    async with recorder_database(monkeypatch, file_backed_database_url(tmp_path)) as session_factory:
        yield session_factory


@pytest.fixture(name="actors")
def actors_fixture(monkeypatch: pytest.MonkeyPatch, recorder_db) -> SimpleNamespace:
    actors = SimpleNamespace(pushed=[])

    async def record_push(users):
        actors.pushed.extend((user.id, user.status) for user in users)

    async def nothing(*_args, **_kwargs):
        return None

    monkeypatch.setattr(review_users, "sync_users", record_push)
    monkeypatch.setattr(review_users, "_notify_status_change", nothing)
    monkeypatch.setattr(review_users, "_notify_next_plan", nothing)
    monkeypatch.setattr(review_users, "GetDB", record_usages.GetDB)
    monkeypatch.setattr(status_review, "GetDB", record_usages.GetDB)
    return actors


def _needs_row_locks() -> None:
    if record_usages.engine.dialect.name == "sqlite":
        pytest.skip("row locks need a server database")


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


async def _on_hold_user_the_tick_limits(monkeypatch: pytest.MonkeyPatch, recorder_db) -> tuple[int, CountingNode]:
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
                data_limit=DATA_LIMIT,
                used_traffic=DATA_LIMIT - 100,
            )
        )
        await session.commit()
    node = CountingNode(node_id, {user_id: 200})
    monkeypatch.setattr(record_usages.node_manager, "get_healthy_nodes", AsyncMock(return_value=[(node.node_id, node)]))
    return user_id, node


async def _admin_lowers_the_limit(recorder_db, user_id: int) -> None:
    async with recorder_db() as session:
        await modify_user(session, await get_user_by_id(session, user_id), UserModify(data_limit=LOWERED))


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


def _outcome(stored: SimpleNamespace, window: list[datetime]) -> dict:
    started = None if stored.expire is None else stored.expire - timedelta(seconds=DURATION)
    return {
        "status": stored.status,
        "plan started inside the window of the actor that won": started is not None
        and window[0] - CLOCK_SLACK <= started <= window[-1] + CLOCK_SLACK,
        "on_hold_expire_duration": stored.on_hold_expire_duration,
        "on_hold_timeout": stored.on_hold_timeout,
        "data_limit": stored.data_limit,
        "used_traffic": stored.used_traffic,
    }


STARTED_ONCE_LOWERED_AND_BILLED = {
    "status": UserStatus.limited,
    "plan started inside the window of the actor that won": True,
    "on_hold_expire_duration": None,
    "on_hold_timeout": None,
    "data_limit": LOWERED,
    "used_traffic": DATA_LIMIT + 100,
}


@pytest.mark.asyncio
async def test_an_admin_lowering_the_limit_between_the_billing_and_the_tick_limit_starts_the_plan_once(
    monkeypatch: pytest.MonkeyPatch, recorder_db, actors
):
    user_id, _ = await _on_hold_user_the_tick_limits(monkeypatch, recorder_db)
    real_enforce = record_usages.enforce_user_limits_now
    window: list[datetime] = []

    async def the_admin_lowers_the_limit_then_the_tick_enforces(user_ids):
        window.append(datetime.now(UTC))
        await _admin_lowers_the_limit(recorder_db, user_id)
        window.append(datetime.now(UTC))
        await asyncio.sleep(SECOND_ACTOR_DELAY)
        await real_enforce(user_ids)

    monkeypatch.setattr(record_usages, "enforce_user_limits_now", the_admin_lowers_the_limit_then_the_tick_enforces)

    await asyncio.wait_for(record_usages._record_user_usages_impl(), BOUND)

    assert _outcome(await _stored(recorder_db, user_id), window) == STARTED_ONCE_LOWERED_AND_BILLED
    assert actors.pushed == []


@pytest.mark.asyncio
async def test_control_an_admin_lowering_the_limit_after_the_tick_started_the_plan_does_not_start_it_again(
    monkeypatch: pytest.MonkeyPatch, recorder_db, actors
):
    user_id, _ = await _on_hold_user_the_tick_limits(monkeypatch, recorder_db)
    window = [datetime.now(UTC)]
    await asyncio.wait_for(record_usages._record_user_usages_impl(), BOUND)
    window.append(datetime.now(UTC))
    started = (await _stored(recorder_db, user_id)).expire
    await asyncio.sleep(SECOND_ACTOR_DELAY)

    await _admin_lowers_the_limit(recorder_db, user_id)

    stored = await _stored(recorder_db, user_id)
    assert _outcome(stored, window) == STARTED_ONCE_LOWERED_AND_BILLED
    assert stored.expire == started
    assert actors.pushed == [(user_id, UserStatus.limited)]


@pytest.mark.asyncio
async def test_a_tick_waiting_behind_the_admin_lowering_the_limit_leaves_one_plan_start(
    monkeypatch: pytest.MonkeyPatch, recorder_db, actors
):
    _needs_row_locks()
    user_id, node = await _on_hold_user_the_tick_limits(monkeypatch, recorder_db)
    admin_holds_the_row = asyncio.Event()
    release_the_admin = asyncio.Event()
    real_refresh = user_crud.refresh_user_state_for_update

    async def refresh_then_hold_the_row(db, db_user, *args, **kwargs):
        found = await real_refresh(db, db_user, *args, **kwargs)
        if db_user.id == user_id and not admin_holds_the_row.is_set():
            admin_holds_the_row.set()
            await release_the_admin.wait()
        return found

    monkeypatch.setattr(user_crud, "refresh_user_state_for_update", refresh_then_hold_the_row)

    window = [datetime.now(UTC)]
    tasks = [asyncio.create_task(_admin_lowers_the_limit(recorder_db, user_id))]
    tick_waited = False
    try:
        await asyncio.wait_for(admin_holds_the_row.wait(), BOUND)
        tasks.append(asyncio.create_task(record_usages._record_user_usages_impl()))
        await asyncio.wait_for(node.read_issued.wait(), BOUND)
        await asyncio.sleep(1.0)
        tick_waited = not tasks[1].done()
    finally:
        release_the_admin.set()
        outcomes = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), BOUND)
    window.append(datetime.now(UTC))

    assert [repr(outcome) for outcome in outcomes if isinstance(outcome, BaseException)] == []
    assert tick_waited
    assert _outcome(await _stored(recorder_db, user_id), window) == STARTED_ONCE_LOWERED_AND_BILLED
    assert actors.pushed == []


@pytest.mark.asyncio
async def test_control_an_admin_waiting_behind_the_tick_limit_lock_does_not_start_the_plan_again(
    monkeypatch: pytest.MonkeyPatch, recorder_db, actors
):
    _needs_row_locks()
    user_id, _ = await _on_hold_user_the_tick_limits(monkeypatch, recorder_db)
    tick_holds_the_row = asyncio.Event()
    release_the_tick = asyncio.Event()
    admin_reached_the_lock = asyncio.Event()
    real_update = review_users.update_users_status
    real_refresh = user_crud.refresh_user_state_for_update

    async def limit_once_the_admin_waits(db, users, status):
        if status == UserStatus.limited and not tick_holds_the_row.is_set():
            tick_holds_the_row.set()
            await release_the_tick.wait()
        return await real_update(db, users, status)

    async def traced_refresh(db, db_user, *args, **kwargs):
        admin_reached_the_lock.set()
        return await real_refresh(db, db_user, *args, **kwargs)

    monkeypatch.setattr(review_users, "update_users_status", limit_once_the_admin_waits)
    monkeypatch.setattr(user_crud, "refresh_user_state_for_update", traced_refresh)

    window = [datetime.now(UTC)]
    tasks = [asyncio.create_task(record_usages._record_user_usages_impl())]
    admin_waited = False
    try:
        await asyncio.wait_for(tick_holds_the_row.wait(), BOUND)
        window.append(datetime.now(UTC))
        tasks.append(asyncio.create_task(_admin_lowers_the_limit(recorder_db, user_id)))
        await asyncio.wait_for(admin_reached_the_lock.wait(), BOUND)
        await asyncio.sleep(SECOND_ACTOR_DELAY)
        admin_waited = not tasks[1].done()
    finally:
        release_the_tick.set()
        outcomes = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), BOUND)

    assert [repr(outcome) for outcome in outcomes if isinstance(outcome, BaseException)] == []
    assert admin_waited
    assert _outcome(await _stored(recorder_db, user_id), window) == STARTED_ONCE_LOWERED_AND_BILLED
    assert actors.pushed == [(user_id, UserStatus.limited)]
