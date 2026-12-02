import asyncio
from datetime import UTC, datetime as dt
from uuid import uuid4

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import OperationalError

import app.node.user as node_user
from app.db.models import User
from app.fork import speed_wire
from app.fork.crud import speed as speed_crud
from app.fork.models.speed import PerNodeCapStatus, SpeedLevel, UserSpeedAssignment
from app.fork.operation import speed_push
from app.fork.speed_wire import speed_email
from app.jobs import record_usages
from app.models.proxy import ProxyTable
from tests.api import TestSession
from tests.fork.speed_helpers import SpeedNode
from tests.fork.test_speed_delivery import _assign, _level, _nodes, _states, _users

MORE_THAN_SQLITE_BINDS = 32_800


def test_the_speed_email_is_the_user_id_without_building_a_node_user(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("speed_email built a node user")

    monkeypatch.setattr(node_user, "_serialize_user_for_node", refuse)
    monkeypatch.setattr(speed_wire, "_serialize_user_for_node", refuse, raising=False)

    assert speed_email(9_007_199_254_740_993) == "9007199254740993"


async def _seed_capped(prefix: str, count: int, level_id: int) -> int:
    now = dt.now(UTC)
    revision = speed_crud.epoch_microseconds()
    settings = ProxyTable().dict(no_obj=True)
    async with TestSession() as db:
        await db.execute(
            insert(User.__table__),
            [{"username": f"{prefix}{i}", "created_at": now, "proxy_settings": settings} for i in range(count)],
        )
        user_ids = (await db.execute(select(User.id).where(User.username.like(f"{prefix}%")))).scalars().all()
        await db.execute(
            insert(UserSpeedAssignment.__table__),
            [{"user_id": i, "level_id": level_id, "cap_revision": revision, "assigned_at": now} for i in user_ids],
        )
        await db.commit()
        return len(user_ids)


async def _drop_capped(prefix: str, node_id: int) -> None:
    async with TestSession() as db:
        doomed = select(User.id).where(User.username.like(f"{prefix}%"))
        await db.execute(delete(PerNodeCapStatus).where(PerNodeCapStatus.node_id == node_id))
        await db.execute(delete(UserSpeedAssignment).where(UserSpeedAssignment.user_id.in_(doomed)))
        await db.execute(delete(User).where(User.username.like(f"{prefix}%")))
        await db.commit()


async def test_more_capped_users_than_sqlite_bind_slots_all_land_not_supported(fleet):
    (node_id,) = await _nodes(fleet, 1)
    fleet.install({node_id: SpeedNode(supported=False)})
    level = await _level(fleet, 10)
    prefix = f"spdbig{uuid4().hex[:6]}_"
    try:
        seeded = await _seed_capped(prefix, MORE_THAN_SQLITE_BINDS, level.id)

        await speed_push.run_speed_reconcile()

        async with TestSession() as db:
            states = dict(
                (
                    await db.execute(
                        select(PerNodeCapStatus.state, func.count())
                        .where(PerNodeCapStatus.node_id == node_id)
                        .group_by(PerNodeCapStatus.state)
                    )
                ).all()
            )
    finally:
        await _drop_capped(prefix, node_id)

    assert seeded == MORE_THAN_SQLITE_BINDS
    assert states == {"not_supported": MORE_THAN_SQLITE_BINDS}


def _count_transactions(monkeypatch) -> list[int]:
    calls = []
    real = record_usages.run_in_retried_transaction

    async def counted(operation, *args, **kwargs):
        calls.append(1)
        return await real(operation, *args, **kwargs)

    monkeypatch.setattr(record_usages, "run_in_retried_transaction", counted)
    return calls


async def test_recording_runs_in_transactions_of_at_most_five_hundred_users(fleet, monkeypatch):
    users = await _users(fleet, 1_200)
    (node_id,) = await _nodes(fleet, 1)
    transactions = _count_transactions(monkeypatch)
    level = await _level(fleet, 10)
    entries = []
    for user_id in users:
        entries += await _assign(user_id, level)

    await speed_push._record(
        node_id, speed_push._outcomes(entries, speed_crud.DeliveryResult.unsupported, speed_push.NODE_UNSUPPORTED)
    )

    states = await _states([node_id], users)
    assert len(transactions) == 3
    assert {row.state for row in states.values()} == {"not_supported"}
    assert len(states) == len(users)


async def test_a_deadlocked_recording_chunk_is_retried_and_lands(fleet, monkeypatch):
    (user_id,) = await _users(fleet, 1)
    (node_id,) = await _nodes(fleet, 1)
    entries = await _assign(user_id, await _level(fleet, 10))
    real = speed_crud.record_outcomes
    attempts = []

    async def deadlock_once(db, *args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise OperationalError("UPDATE fork_node_cap_status", {}, Exception(1213, "Deadlock found"))
        return await real(db, *args, **kwargs)

    monkeypatch.setattr(speed_crud, "record_outcomes", deadlock_once)

    await speed_push._record(
        node_id, speed_push._outcomes(entries, speed_crud.DeliveryResult.unsupported, speed_push.NODE_UNSUPPORTED)
    )

    assert len(attempts) == 2
    assert (await _states([node_id], [user_id]))[(node_id, user_id)].state == "not_supported"


async def test_assign_reads_the_level_after_the_counter_lock_not_from_an_older_read_view(fleet):
    (user_id,) = await _users(fleet, 1)
    level = await _level(fleet, 10)
    async with TestSession() as viewer, TestSession() as editor:
        assert (await viewer.execute(select(SpeedLevel.down_mbps).where(SpeedLevel.id == level.id))).scalar() == 10
        await editor.execute(update(SpeedLevel).where(SpeedLevel.id == level.id).values(down_mbps=20))
        await editor.commit()

        (entry,) = await speed_crud.assign_level(viewer, user_id, level)
        await viewer.commit()

    assert entry.down_bps == 20_000_000


async def test_a_level_edit_reads_assignments_and_scopes_after_the_counter_lock_not_from_an_older_read_view(fleet):
    moved, rescoped, joined = await _users(fleet, 3)
    (node_id,) = await _nodes(fleet, 1)
    level = await _level(fleet, 10)
    other = await _level(fleet, 30)
    await _assign(moved, level)
    await _assign(rescoped, level)
    async with TestSession() as viewer, TestSession() as editor:
        assert (await viewer.execute(select(SpeedLevel.down_mbps).where(SpeedLevel.id == level.id))).scalar() == 10
        await speed_crud.assign_level(editor, moved, other)
        await speed_crud.assign_level(editor, rescoped, level, speed_crud.Scope(frozenset({node_id}), ("spd-edge",)))
        await speed_crud.assign_level(editor, joined, level)
        await editor.commit()

        await speed_crud.lock_commit_counter(viewer)
        edited = await speed_crud.get_level(viewer, level.id, for_update=True)
        edited.down_mbps = 20
        await viewer.flush()
        entries, _fanned_out = await speed_crud.restamp_level(viewer, edited)
        await viewer.commit()

    sent = {int(entry.email): (entry.down_bps, entry.nodes, entry.inbound_tags) for entry in entries}
    assert sent == {
        rescoped: (20_000_000, frozenset({node_id}), ("spd-edge",)),
        joined: (20_000_000, None, ()),
    }


async def test_a_harmless_reorder_of_one_users_diffs_heals_nothing(fleet):
    (user_id,) = await _users(fleet, 1)
    (node_id,) = await _nodes(fleet, 1)
    node = SpeedNode()
    fleet.install({node_id: node})
    fleet.reconciled(node_id)
    older = await _assign(user_id, await _level(fleet, 10))
    newer = await _assign(user_id, await _level(fleet, 20))
    async with TestSession() as db:
        before = await speed_crud.read_commit_revision(db)

    await speed_push.push_entries(newer)
    await speed_push.push_entries(older)
    await asyncio.sleep(0)

    async with TestSession() as db:
        after = await speed_crud.read_commit_revision(db)
    assert [replace_all for _, replace_all, _ in node.requests] == [False, False]
    assert after == before
    assert node.model.enforced()[str(user_id)] == (20_000_000, 0)
    landed = (await _states([node_id], [user_id]))[(node_id, user_id)]
    assert (landed.state, landed.confirmed_revision) == ("applied", newer[0].revision)
