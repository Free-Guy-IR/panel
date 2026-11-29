from __future__ import annotations

import asyncio
import importlib
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import Column, event, select, update
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Session
from sqlalchemy.sql import visitors
from sqlalchemy.sql.util import find_tables

import app.settings as settings_module
from app import notification
from app.db.crud.user import bulk_reset_user_data_usage, get_user_by_id, modify_user, reset_user_data_usage
from app.db.models import Admin, User, UserStatus
from app.jobs import record_usages
from app.models.admin import AdminDetails, AdminRoleData
from app.models.user import BulkUsersSelection, UserModify, UserStatusToggle
from app.operation import OperatorType, admin as admin_operation, user as user_operation
from app.operation.admin import AdminOperation
from app.operation.user import UserOperation
from tests.test_recorder_harness import file_backed_database_url, recorder_database, seed_users_and_nodes

OWNER = AdminDetails(id=None, username="owner", role=AdminRoleData(id=1, name="owner", is_owner=True))
DURATION = 30 * 86400
DATA_LIMIT = 1000
BOUND = 60
CLOCK_SLACK = timedelta(seconds=2)
SECOND_ACTOR_DELAY = 3.0
WAIT_PAST_THE_CLOCK_SLACK = CLOCK_SLACK.total_seconds() + 2

Actor = Callable[[], Awaitable[object]]


@pytest.fixture(name="recorder_db")
async def recorder_db_fixture(monkeypatch: pytest.MonkeyPatch, tmp_path):
    async with recorder_database(monkeypatch, file_backed_database_url(tmp_path)) as session_factory:
        yield session_factory


@pytest.fixture(autouse=True)
async def quiet(monkeypatch: pytest.MonkeyPatch, recorder_db):
    stored = SimpleNamespace(
        telegram={}, webhook={}, notification_settings={}, notification_enable={}, subscription={}, hwid={}, general={}
    )
    monkeypatch.setattr(settings_module, "stored_settings", AsyncMock(return_value=stored))
    await settings_module.refresh_caches()
    monkeypatch.setattr(UserOperation, "generate_subscription_url", staticmethod(AsyncMock(return_value="")))
    for name in ("user_status_change", "modify_user"):
        monkeypatch.setattr(notification, name, AsyncMock())
    monkeypatch.setattr(user_operation, "sync_user", AsyncMock())
    monkeypatch.setattr(user_operation, "sync_users", AsyncMock())
    monkeypatch.setattr(admin_operation, "sync_users", AsyncMock())
    yield
    await settings_module.refresh_caches()


def _needs_row_locks() -> None:
    if record_usages.engine.dialect.name == "sqlite":
        pytest.skip("row locks need a server database")


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


async def _disabled_hold_over_its_limit(recorder_db) -> tuple[int, int]:
    admin_id, (user_id,), _ = await seed_users_and_nodes(recorder_db, user_count=1, node_count=0)
    async with recorder_db() as session:
        await session.execute(
            update(User)
            .where(User.id == user_id)
            .values(
                status=UserStatus.disabled,
                expire=None,
                on_hold_expire_duration=DURATION,
                on_hold_timeout=datetime.now(UTC) - timedelta(hours=1),
                data_limit=DATA_LIMIT,
                used_traffic=DATA_LIMIT + 100,
            )
        )
        await session.commit()
    return admin_id, user_id


async def _limited_hold_over_its_limit(recorder_db) -> int:
    _, (user_id,), _ = await seed_users_and_nodes(recorder_db, user_count=1, node_count=0)
    async with recorder_db() as session:
        await session.execute(
            update(User)
            .where(User.id == user_id)
            .values(
                status=UserStatus.limited,
                expire=None,
                on_hold_expire_duration=DURATION,
                on_hold_timeout=datetime.now(UTC) + timedelta(days=3),
                data_limit=DATA_LIMIT,
                used_traffic=DATA_LIMIT + 100,
            )
        )
        await session.commit()
    return user_id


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


def _started_inside(stored: SimpleNamespace, window: list[datetime]) -> dict:
    started = None if stored.expire is None else stored.expire - timedelta(seconds=DURATION)
    return {
        "status": stored.status,
        "plan started inside the window": started is not None
        and window[0] - CLOCK_SLACK <= started <= window[-1] + CLOCK_SLACK,
        "on_hold_expire_duration": stored.on_hold_expire_duration,
        "on_hold_timeout": stored.on_hold_timeout,
    }


STARTED_AND_LIMITED = {
    "status": UserStatus.limited,
    "plan started inside the window": True,
    "on_hold_expire_duration": None,
    "on_hold_timeout": None,
}
STARTED_AND_ACTIVE = {**STARTED_AND_LIMITED, "status": UserStatus.active}


def _toggle_enable(recorder_db, user_id: int) -> Actor:
    async def act():
        async with recorder_db() as db:
            db_user = await get_user_by_id(db, user_id)
            await UserOperation(OperatorType.API)._set_user_disabled(
                db, db_user, UserStatusToggle(disabled=False), OWNER
            )

    return act


def _bulk_enable(recorder_db, user_id: int) -> Actor:
    async def act():
        async with recorder_db() as db:
            await UserOperation(OperatorType.API).bulk_enable_users(db, BulkUsersSelection(ids={user_id}), OWNER)

    return act


def _activate_all(recorder_db, admin_id: int) -> Actor:
    async def act():
        async with recorder_db() as db:
            db_admin = await db.get(Admin, admin_id)
            await AdminOperation(OperatorType.API)._activate_all_disabled_users_for_admin(db, db_admin, OWNER)

    return act


def _reset(recorder_db, user_id: int) -> Actor:
    async def act():
        async with recorder_db() as db:
            await reset_user_data_usage(db, await get_user_by_id(db, user_id))

    return act


def _bulk_reset(recorder_db, user_id: int) -> Actor:
    async def act():
        async with recorder_db() as db:
            await bulk_reset_user_data_usage(db, [await get_user_by_id(db, user_id)])

    return act


def _raise_limit(recorder_db, user_id: int) -> Actor:
    async def act():
        async with recorder_db() as db:
            await modify_user(db, await get_user_by_id(db, user_id), UserModify(data_limit=10 * DATA_LIMIT))

    return act


@pytest.mark.asyncio
async def test_bulk_set_user_status_to_active_starts_the_plan_of_a_disabled_hold_over_its_limit(recorder_db):
    _, user_id = await _disabled_hold_over_its_limit(recorder_db)
    window = [datetime.now(UTC)]

    async with recorder_db() as db:
        db_user = await get_user_by_id(db, user_id)
        await UserOperation(OperatorType.API)._bulk_set_user_status(db, [db_user], UserStatus.active, OWNER)
    window.append(datetime.now(UTC))

    assert _started_inside(await _stored(recorder_db, user_id), window) == STARTED_AND_LIMITED


@pytest.mark.asyncio
async def test_control_enabling_the_same_hold_through_every_path_in_turn_starts_its_plan_once(recorder_db):
    admin_id, user_id = await _disabled_hold_over_its_limit(recorder_db)
    window = [datetime.now(UTC)]
    await _toggle_enable(recorder_db, user_id)()
    window.append(datetime.now(UTC))
    first = await _stored(recorder_db, user_id)
    await asyncio.sleep(CLOCK_SLACK.total_seconds() + 1)

    await _bulk_enable(recorder_db, user_id)()
    await _activate_all(recorder_db, admin_id)()
    async with recorder_db() as db:
        db_user = await get_user_by_id(db, user_id)
        await UserOperation(OperatorType.API)._bulk_set_user_status(db, [db_user], UserStatus.active, OWNER)

    stored = await _stored(recorder_db, user_id)
    assert _started_inside(first, window) == STARTED_AND_LIMITED
    assert stored.expire == first.expire


async def _holder_then_waiter(
    monkeypatch: pytest.MonkeyPatch,
    recorder_db,
    user_id: int,
    *,
    holder: Actor,
    hold_at: str,
    waiter: Actor,
    wait_at: str,
    announce_waiter: bool = False,
    settle: float = 1.0,
) -> tuple[SimpleNamespace, SimpleNamespace, list[datetime], bool]:
    holds = asyncio.Event()
    release = asyncio.Event()
    reached = asyncio.Event()
    holder_checked = asyncio.Event()
    hold_module_name, hold_name = hold_at.rsplit(".", 1)
    wait_module_name, wait_name = wait_at.rsplit(".", 1)
    hold_module = importlib.import_module(hold_module_name)
    wait_module = importlib.import_module(wait_module_name)
    real_hold = getattr(hold_module, hold_name)
    real_wait = getattr(wait_module, wait_name)

    async def hold_after(*args, **kwargs):
        result = await real_hold(*args, **kwargs)
        if not holds.is_set():
            holds.set()
            await release.wait()
        return result

    async def wait_before(*args, **kwargs):
        reached.set()
        result = await real_wait(*args, **kwargs)
        await holder_checked.wait()
        await asyncio.sleep(SECOND_ACTOR_DELAY)
        return result

    async def announced_waiter():
        reached.set()
        return await waiter()

    monkeypatch.setattr(hold_module, hold_name, hold_after)
    holder_task = asyncio.create_task(holder())
    tasks = [holder_task]
    waited = False
    window: list[datetime] = []
    after_holder = None
    try:
        await asyncio.wait_for(holds.wait(), BOUND)
        monkeypatch.setattr(wait_module, wait_name, wait_before)
        waiter_task = asyncio.create_task(announced_waiter() if announce_waiter else waiter())
        tasks.append(waiter_task)
        await asyncio.wait_for(reached.wait(), BOUND)
        await asyncio.sleep(settle)
        waited = not waiter_task.done()
        window.append(datetime.now(UTC))
        release.set()
        await asyncio.wait_for(asyncio.shield(holder_task), BOUND)
        window.append(datetime.now(UTC))
        after_holder = await _stored(recorder_db, user_id)
    finally:
        release.set()
        holder_checked.set()
        outcomes = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), BOUND)
    assert [repr(outcome) for outcome in outcomes if isinstance(outcome, BaseException)] == []
    return after_holder, await _stored(recorder_db, user_id), window, waited


@pytest.mark.asyncio
async def test_an_admin_wide_activation_waiting_behind_a_single_enable_does_not_start_the_plan_again(
    monkeypatch: pytest.MonkeyPatch, recorder_db
):
    _needs_row_locks()
    admin_id, user_id = await _disabled_hold_over_its_limit(recorder_db)

    after_holder, final, window, waited = await _holder_then_waiter(
        monkeypatch,
        recorder_db,
        user_id,
        holder=_toggle_enable(recorder_db, user_id),
        hold_at="app.operation.user.refresh_user_state_for_update",
        waiter=_activate_all(recorder_db, admin_id),
        wait_at="app.fork.crud.admin_scope.lock_user_rows",
    )

    assert waited
    assert _started_inside(after_holder, window) == STARTED_AND_LIMITED
    assert final == after_holder


@pytest.mark.asyncio
async def test_a_single_enable_waiting_behind_an_admin_wide_activation_does_not_start_the_plan_again(
    monkeypatch: pytest.MonkeyPatch, recorder_db
):
    _needs_row_locks()
    admin_id, user_id = await _disabled_hold_over_its_limit(recorder_db)

    after_holder, final, window, waited = await _holder_then_waiter(
        monkeypatch,
        recorder_db,
        user_id,
        holder=_activate_all(recorder_db, admin_id),
        hold_at="app.fork.operation.admin_scope.close_active_restrictions",
        waiter=_toggle_enable(recorder_db, user_id),
        wait_at="app.operation.user.lock_user_rows",
    )

    assert waited
    assert _started_inside(after_holder, window) == STARTED_AND_LIMITED
    assert final == after_holder


@pytest.mark.asyncio
async def test_a_single_enable_waiting_behind_a_bulk_enable_does_not_start_the_plan_again(
    monkeypatch: pytest.MonkeyPatch, recorder_db
):
    _needs_row_locks()
    _, user_id = await _disabled_hold_over_its_limit(recorder_db)

    after_holder, final, window, waited = await _holder_then_waiter(
        monkeypatch,
        recorder_db,
        user_id,
        holder=_bulk_enable(recorder_db, user_id),
        hold_at="app.operation.user.refresh_users_state_for_update",
        waiter=_toggle_enable(recorder_db, user_id),
        wait_at="app.operation.user.lock_user_rows",
    )

    assert waited
    assert _started_inside(after_holder, window) == STARTED_AND_LIMITED
    assert final == after_holder


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("holder", "waiter"),
    [(_reset, _bulk_reset), (_bulk_reset, _reset)],
    ids=["bulk_reset_behind_single_reset", "single_reset_behind_bulk_reset"],
)
async def test_a_reset_waiting_behind_another_reset_does_not_start_the_plan_of_a_limited_hold_again(
    monkeypatch: pytest.MonkeyPatch, recorder_db, holder, waiter
):
    _needs_row_locks()
    user_id = await _limited_hold_over_its_limit(recorder_db)

    after_holder, final, window, waited = await _holder_then_waiter(
        monkeypatch,
        recorder_db,
        user_id,
        holder=holder(recorder_db, user_id),
        hold_at="app.db.crud.user.bump_usage_epoch",
        waiter=waiter(recorder_db, user_id),
        wait_at="app.db.crud.user.bump_usage_epoch",
        announce_waiter=True,
        settle=WAIT_PAST_THE_CLOCK_SLACK,
    )

    assert waited
    assert _started_inside(after_holder, window) == STARTED_AND_ACTIVE
    assert final == after_holder


@pytest.mark.asyncio
async def test_a_reset_waiting_behind_a_limit_raise_does_not_start_the_plan_of_a_limited_hold_again(
    monkeypatch: pytest.MonkeyPatch, recorder_db
):
    _needs_row_locks()
    user_id = await _limited_hold_over_its_limit(recorder_db)

    after_holder, final, window, waited = await _holder_then_waiter(
        monkeypatch,
        recorder_db,
        user_id,
        holder=_raise_limit(recorder_db, user_id),
        hold_at="app.db.crud.user.refresh_user_state_for_update",
        waiter=_reset(recorder_db, user_id),
        wait_at="app.db.crud.user.bump_usage_epoch",
        announce_waiter=True,
        settle=WAIT_PAST_THE_CLOCK_SLACK,
    )

    assert waited
    assert _started_inside(after_holder, window) == STARTED_AND_ACTIVE
    assert final == after_holder


@pytest.fixture(name="user_statements")
def user_statements_fixture():
    seen: list[tuple[str, set[str], object]] = []

    def on_orm(state):
        statement = state.statement
        if state.is_select and statement._for_update_arg is not None:
            kind = "lock"
            tables = {table.name for from_ in statement.get_final_froms() for table in find_tables(from_)}
        elif state.is_update:
            kind = "write"
            tables = {statement.table.name}
        else:
            return
        if tables != {"users"} or statement.whereclause is None:
            return
        columns = {
            element.key
            for element in visitors.iterate(statement.whereclause)
            if isinstance(element, Column) and element.table.name == "users"
        }
        seen.append((kind, columns, statement))

    event.listen(Session, "do_orm_execute", on_orm)
    yield seen
    event.remove(Session, "do_orm_execute", on_orm)


@pytest.mark.asyncio
async def test_an_admin_wide_activation_starting_plans_still_locks_and_writes_users_by_primary_key_only(
    recorder_db, user_statements
):
    admin_id, user_id = await _disabled_hold_over_its_limit(recorder_db)
    user_statements.clear()
    window = [datetime.now(UTC)]

    await _activate_all(recorder_db, admin_id)()
    window.append(datetime.now(UTC))

    assert _started_inside(await _stored(recorder_db, user_id), window) == STARTED_AND_LIMITED
    locks = [columns for kind, columns, _ in user_statements if kind == "lock"]
    writes = [(columns, statement) for kind, columns, statement in user_statements if kind == "write"]
    assert locks and len(writes) >= 2, user_statements
    assert all(columns == {"id"} for columns in locks), locks
    owner_checked = record_usages.engine.dialect.name == "sqlite"
    assert all("id" in columns and ("admin_id" in columns) == owner_checked for columns, _ in writes), writes
    for _, statement in writes:
        for dialect in (mysql.dialect(), mysql.dialect(is_mariadb=True)):
            assert str(statement.compile(dialect=dialect)).startswith("UPDATE users FORCE INDEX (PRIMARY) SET "), str(
                statement.compile(dialect=dialect)
            )


@pytest.mark.asyncio
async def test_a_hold_disabled_while_an_admin_wide_activation_was_starting_gets_its_plan_started(
    monkeypatch: pytest.MonkeyPatch, recorder_db
):
    admin_id, user_id = await _disabled_hold_over_its_limit(recorder_db)
    async with recorder_db() as session:
        await session.execute(update(User).where(User.id == user_id).values(status=UserStatus.on_hold))
        await session.commit()
    module = importlib.import_module("app.fork.operation.admin_scope")
    real_lock = module.lock_admin_users
    holds = asyncio.Event()
    release = asyncio.Event()

    async def hold_before_the_locks(*args, **kwargs):
        if not holds.is_set():
            holds.set()
            await release.wait()
        return await real_lock(*args, **kwargs)

    monkeypatch.setattr(module, "lock_admin_users", hold_before_the_locks)
    task = asyncio.create_task(_activate_all(recorder_db, admin_id)())
    try:
        await asyncio.wait_for(holds.wait(), BOUND)
        async with recorder_db() as session:
            await modify_user(session, await get_user_by_id(session, user_id), UserModify(status=UserStatus.disabled))
        assert (await _stored(recorder_db, user_id)).status == UserStatus.disabled
        window = [datetime.now(UTC)]
        release.set()
        await asyncio.wait_for(asyncio.shield(task), BOUND)
        window.append(datetime.now(UTC))
    finally:
        release.set()
        outcomes = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), BOUND)
    assert [repr(outcome) for outcome in outcomes if isinstance(outcome, BaseException)] == []

    assert _started_inside(await _stored(recorder_db, user_id), window) == STARTED_AND_LIMITED
