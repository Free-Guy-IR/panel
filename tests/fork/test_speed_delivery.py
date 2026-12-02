import asyncio
from datetime import UTC, datetime as dt, timedelta as td
from types import SimpleNamespace

import pytest
from PasarGuardNodeBridge import NodeAPIError
from sqlalchemy import delete, event, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.base import Base
from app.db.models import Node, User
from app.fork.crud import speed as speed_crud
from app.fork.models.speed import PerNodeCapStatus, SpeedCommitCounter, UserSpeedAssignment
from app.fork.models.speed_rules import FANOUT_ROW_ID, SpeedFanout
from app.fork.operation import speed_push
from app.fork.operation.node_connect_generation import bump_connect_generation
from app.node import node_manager
from app.operation.node import NodeOperation
from tests.a1_bridge_harness import concurrent_sessions, get_db_for, isolate_node_manager
from tests.api import GetTestDB, TestSession, engine as test_engine
from tests.api.helpers import unique_name
from tests.fork.speed_helpers import (
    NodeModel,
    OldBridgeNode,
    SpeedNode,
    drop_rows,
    seed_nodes,
    seed_users,
    use_contract_messages,
    use_speed_db,
)

TRANSIENT_ERRORS = [
    (500, "backend not initialized", speed_push.NODE_FAILED),
    (503, "core is not started yet", speed_push.NODE_FAILED),
    (503, "unknown ip", speed_push.NODE_FAILED),
    (403, "node is controlled by another client", speed_push.NODE_DECLINED),
    (-1, "Request timed out", speed_push.NODE_UNREACHABLE),
]


class Fleet:
    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch
        self.node_ids: list[int] = []
        self.user_ids: list[int] = []
        self.level_ids: list[int] = []
        self.clock = dt.now(UTC)
        self.ticks = 0.0

    def install(self, nodes: dict) -> None:
        isolate_node_manager(self.monkeypatch, node_manager, nodes)

    def reconciled(self, node_id: int) -> None:
        speed_push._state.mark_reconciled(node_id, True)

    def advance(self, seconds: float) -> None:
        self.clock += td(seconds=seconds)
        self.ticks += seconds


@pytest.fixture
async def fleet(monkeypatch):
    use_contract_messages(monkeypatch)
    monkeypatch.setattr(speed_push, "_state", speed_push.DeliveryState())
    async with TestSession() as db:
        await db.execute(update(SpeedFanout).where(SpeedFanout.id == FANOUT_ROW_ID).values(revision=0))
        await db.commit()
    holder = Fleet(monkeypatch)
    monkeypatch.setattr(speed_push, "utcnow", lambda: holder.clock)
    monkeypatch.setattr(speed_push, "monotonic", lambda: 1_000_000.0 + holder.ticks)
    async with concurrent_sessions() as sessions:
        use_speed_db(monkeypatch, get_db_for(sessions), sessions.kw["bind"])
        yield holder
    async with TestSession() as db:
        await db.execute(delete(PerNodeCapStatus).where(PerNodeCapStatus.node_id.in_(holder.node_ids)))
        await db.commit()
    await drop_rows(User, holder.user_ids)
    await drop_rows(Node, holder.node_ids)
    async with TestSession() as db:
        for level_id in holder.level_ids:
            level = await speed_crud.get_level(db, level_id)
            if level is not None:
                await db.delete(level)
        await db.commit()


async def _nodes(fleet: Fleet, count: int) -> list[int]:
    ids = await seed_nodes(count)
    fleet.node_ids.extend(ids)
    return ids


async def _users(fleet: Fleet, count: int) -> list[int]:
    ids = await seed_users(count)
    fleet.user_ids.extend(ids)
    return ids


async def _level(fleet: Fleet, down_mbps: int, up_mbps: int | None = None):
    async with TestSession() as db:
        level = await speed_crud.add_level(db, unique_name("dl"), down_mbps, up_mbps)
        await db.commit()
    fleet.level_ids.append(level.id)
    return level


async def _assign(user_id: int, level):
    async with TestSession() as db:
        entries = await speed_crud.assign_level(db, user_id, level)
        await db.commit()
    return entries


async def _states(node_ids, user_ids) -> dict[tuple[int, int], PerNodeCapStatus]:
    async with TestSession() as db:
        rows = (
            await db.execute(
                select(PerNodeCapStatus).where(
                    PerNodeCapStatus.node_id.in_(node_ids), PerNodeCapStatus.user_id.in_(user_ids)
                )
            )
        ).scalars()
        return {(row.node_id, row.user_id): row for row in rows}


async def test_a_push_reaches_every_supporting_node_and_records_each_answer(fleet):
    users = await _users(fleet, 2)
    node_ids = await _nodes(fleet, 4)
    rejecting = SpeedNode(rejected={str(users[1]): "revision must not be zero"})
    nodes = {
        node_ids[0]: SpeedNode(),
        node_ids[1]: rejecting,
        node_ids[2]: SpeedNode(supported=False),
        node_ids[3]: OldBridgeNode(),
    }
    fleet.install(nodes)
    level = await _level(fleet, 10)
    entries = await _assign(users[0], level) + await _assign(users[1], level)

    await speed_push.push_entries(entries)

    sent = [(entry.email, entry.down_bps, entry.up_bps, entry.revision) for entry in entries]
    assert nodes[node_ids[0]].requests == [(sent, False, 0)]
    assert rejecting.requests == [(sent, False, 0)]
    states = await _states(node_ids, users)
    for user_id, entry in zip(users, entries, strict=True):
        applied = states[(node_ids[0], user_id)]
        assert (applied.state, applied.confirmed_revision) == ("applied", entry.revision)
        assert states[(node_ids[2], user_id)].state == "not_supported"
        assert states[(node_ids[3], user_id)].state == "not_supported"
    assert states[(node_ids[1], users[0])].state == "applied"
    refused = states[(node_ids[1], users[1])]
    assert refused.state == "not_applied"
    assert refused.reason == speed_push.NODE_REFUSED_CAP
    assert refused.attempts == 1
    assert refused.next_attempt_at.replace(tzinfo=UTC) > fleet.clock


@pytest.mark.parametrize(("code", "detail", "category"), TRANSIENT_ERRORS)
async def test_transient_node_errors_leave_the_cap_not_applied_and_it_lands_on_retry(fleet, code, detail, category):
    (user_id,) = await _users(fleet, 1)
    (node_id,) = await _nodes(fleet, 1)
    node = SpeedNode()
    node.error = NodeAPIError(code, detail)
    fleet.install({node_id: node})
    fleet.reconciled(node_id)
    level = await _level(fleet, 10)
    entries = await _assign(user_id, level)

    await speed_push.push_entries(entries)

    failed = (await _states([node_id], [user_id]))[(node_id, user_id)]
    assert failed.state == "not_applied"
    assert failed.reason == category
    assert detail not in failed.reason
    assert failed.next_attempt_at is None

    node.error = None
    await speed_push.run_speed_reconcile()

    assert node.requests == [([(str(user_id), 10_000_000, 0, entries[0].revision)], False, 0)]
    landed = (await _states([node_id], [user_id]))[(node_id, user_id)]
    assert (landed.state, landed.confirmed_revision, landed.reason) == ("applied", entries[0].revision, None)


async def test_a_rejected_entry_backs_off_instead_of_spinning(fleet):
    (user_id,) = await _users(fleet, 1)
    (node_id,) = await _nodes(fleet, 1)
    node = SpeedNode(rejected={str(user_id): "store is read-only"})
    fleet.install({node_id: node})
    fleet.reconciled(node_id)
    level = await _level(fleet, 10)
    await speed_push.push_entries(await _assign(user_id, level))

    await speed_push.run_speed_reconcile()
    assert len(node.requests) == 1

    fleet.advance(3600)
    await speed_push.run_speed_reconcile()
    assert len(node.requests) == 2
    retried = (await _states([node_id], [user_id]))[(node_id, user_id)]
    assert retried.attempts == 2
    assert retried.reason == speed_push.NODE_REFUSED_CAP


async def test_a_late_success_of_an_older_push_never_marks_a_newer_cap_applied(fleet):
    (user_id,) = await _users(fleet, 1)
    (node_id,) = await _nodes(fleet, 1)
    node = SpeedNode()
    fleet.install({node_id: node})
    fleet.reconciled(node_id)
    older = await _assign(user_id, await _level(fleet, 10))
    newer = await _assign(user_id, await _level(fleet, 20))

    node.error = NodeAPIError(503, "core is not started yet")
    await speed_push.push_entries(newer)
    node.error = None
    await speed_push.push_entries(older)

    late = (await _states([node_id], [user_id]))[(node_id, user_id)]
    assert late.state == "not_applied"
    assert late.confirmed_revision == older[0].revision

    await speed_push.run_speed_reconcile()

    assert node.requests[-1] == ([(str(user_id), 20_000_000, 0, newer[0].revision)], False, 0)
    healed = (await _states([node_id], [user_id]))[(node_id, user_id)]
    assert (healed.state, healed.confirmed_revision) == ("applied", newer[0].revision)


async def test_a_connect_sends_a_replace_all_whose_snapshot_revision_is_the_counter(fleet):
    capped, cleared = await _users(fleet, 2)
    (node_id,) = await _nodes(fleet, 1)
    node = SpeedNode()
    fleet.install({node_id: node})
    fleet.reconciled(node_id)
    level = await _level(fleet, 15, 3)
    kept = await _assign(capped, level)
    await _assign(cleared, level)
    await _assign(cleared, None)

    await NodeOperation._add_extra_cores(node, SimpleNamespace(id=node_id, name="n"), None)
    await speed_push.run_speed_reconcile()

    async with TestSession() as db:
        counter = await speed_crud.read_commit_revision(db)
    entries, replace_all, snapshot_revision = node.requests[-1]
    assert replace_all is True
    assert snapshot_revision == counter
    assert [entry for entry in entries if entry[0] in {str(capped), str(cleared)}] == [
        (str(capped), 15_000_000, 3_000_000, kept[0].revision)
    ]
    assert (await _states([node_id], [capped]))[(node_id, capped)].state == "applied"

    sent = len(node.requests)
    await speed_push.run_speed_reconcile()
    assert len(node.requests) == sent

    bump_connect_generation(node_id)
    await speed_push.run_speed_reconcile()
    assert len(node.requests) == sent + 1
    assert node.requests[-1][1] is True


async def test_the_snapshot_reads_the_counter_before_the_assignments(fleet, monkeypatch):
    first, late = await _users(fleet, 2)
    level = await _level(fleet, 10)
    await _assign(first, level)
    late_entries: list = []
    originals = {name: getattr(speed_crud, name) for name in ("read_commit_revision", "_cap_entries")}

    async with concurrent_sessions() as sessions:

        def a_cap_commits_right_after_the_first_read(name):
            async def read(db, *args):
                value = await originals[name](db, *args)
                if not late_entries:
                    async with sessions() as other:
                        late_entries.extend(await speed_crud.assign_level(other, late, level))
                        await other.commit()
                return value

            return read

        for name in originals:
            monkeypatch.setattr(speed_crud, name, a_cap_commits_right_after_the_first_read(name))
        async with sessions() as db:
            snapshot_revision, entries = await speed_crud.speed_snapshot(db, 1)

    late_entry = late_entries[0]
    assert snapshot_revision < late_entry.revision
    listed = [(entry.email, entry.down_bps, entry.up_bps, entry.revision) for entry in entries]
    diff = [(late_entry.email, late_entry.down_bps, late_entry.up_bps, late_entry.revision)]

    diff_first = NodeModel()
    diff_first.diff(diff)
    diff_first.replace_all(listed, snapshot_revision)
    snapshot_first = NodeModel()
    snapshot_first.replace_all(listed, snapshot_revision)
    snapshot_first.diff(diff)

    assert diff_first.capped(late_entry.email)
    assert snapshot_first.capped(late_entry.email)

    stale_listing = [entry for entry in listed if entry[0] != late_entry.email]
    wrong_diff_first = NodeModel()
    wrong_diff_first.diff(diff)
    wrong_diff_first.replace_all(stale_listing, late_entry.revision)
    wrong_snapshot_first = NodeModel()
    wrong_snapshot_first.replace_all(stale_listing, late_entry.revision)
    wrong_snapshot_first.diff(diff)
    assert not wrong_diff_first.capped(late_entry.email)
    assert not wrong_snapshot_first.capped(late_entry.email)


async def test_a_periodic_replace_all_prunes_a_deleted_user(fleet):
    kept, deleted = await _users(fleet, 2)
    (node_id,) = await _nodes(fleet, 1)
    node = SpeedNode()
    fleet.install({node_id: node})
    level = await _level(fleet, 10)
    await _assign(kept, level)
    await _assign(deleted, level)
    model = NodeModel()

    await speed_push.run_speed_reconcile()
    entries, replace_all, snapshot_revision = node.requests[-1]
    assert replace_all is True
    model.replace_all(entries, snapshot_revision)
    assert model.capped(str(deleted))

    await drop_rows(User, [deleted])
    fleet.advance(speed_push.RECONCILE_INTERVAL_SECONDS + 1)
    await speed_push.run_speed_reconcile()

    entries, replace_all, snapshot_revision = node.requests[-1]
    assert replace_all is True
    model.replace_all(entries, snapshot_revision)
    assert not model.capped(str(deleted))
    assert model.capped(str(kept))


async def test_a_clear_that_failed_is_retried_with_its_own_revision(fleet):
    (user_id,) = await _users(fleet, 1)
    (node_id,) = await _nodes(fleet, 1)
    node = SpeedNode()
    fleet.install({node_id: node})
    fleet.reconciled(node_id)
    level = await _level(fleet, 10)
    await speed_push.push_entries(await _assign(user_id, level))
    assert (await _states([node_id], [user_id]))[(node_id, user_id)].state == "applied"

    node.error = NodeAPIError(503, "core is not started yet")
    clear = await _assign(user_id, None)
    await speed_push.push_entries(clear)
    pending = (await _states([node_id], [user_id]))[(node_id, user_id)]
    assert (pending.state, pending.revision) == ("not_applied", clear[0].revision)

    node.error = None
    await speed_push.run_speed_reconcile()

    assert node.requests[-1] == ([(str(user_id), 0, 0, clear[0].revision)], False, 0)
    assert (await _states([node_id], [user_id])) == {}


async def test_a_fresh_counter_starts_above_every_earlier_revision(tmp_path):
    started = speed_crud.epoch_microseconds()
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'counter.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def _foreign_keys(dbapi_connection, _record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with sessions() as db:
            assert await speed_crud.read_commit_revision(db) == 0
            first = await speed_crud.next_commit_revision(db)
            await db.commit()
        async with sessions() as db:
            second = await speed_crud.next_commit_revision(db)
            await db.commit()
            assert await speed_crud.read_commit_revision(db) == second
    finally:
        await engine.dispose()

    assert first > started
    assert second == first + 1


class Warnings:
    def __init__(self):
        self.lines: list[str] = []

    def warning(self, message, *args):
        self.lines.append(message % args if args else message)

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


async def _counter() -> int:
    async with TestSession() as db:
        return await speed_crud.read_commit_revision(db)


def _spy_records(monkeypatch) -> list[tuple[int, list]]:
    calls: list[tuple[int, list]] = []
    original = speed_crud.record_outcomes

    async def spy(db, node_id, outcomes, now):
        outcomes = list(outcomes)
        calls.append((node_id, outcomes))
        await original(db, node_id, outcomes, now)

    monkeypatch.setattr(speed_crud, "record_outcomes", spy)
    return calls


async def test_a_node_ahead_of_a_rolled_back_counter_is_healed_in_one_push(fleet, monkeypatch):
    (user_id,) = await _users(fleet, 1)
    (node_id,) = await _nodes(fleet, 1)
    floor = await _counter() + 1_000_000_000
    node = SpeedNode(model=NodeModel(floor=floor))
    fleet.install({node_id: node})
    fleet.reconciled(node_id)
    warnings = Warnings()
    monkeypatch.setattr(speed_push, "logger", warnings)
    records = _spy_records(monkeypatch)
    entries = await _assign(user_id, await _level(fleet, 10))
    assert entries[0].revision < floor

    await speed_push.push_entries(entries)

    assert [replace_all for _, replace_all, _ in node.requests] == [False, True]
    assert node.requests[1][2] >= floor
    assert node.model.enforced()[str(user_id)] == (10_000_000, 0)
    accepted = [
        outcome
        for _, outcomes in records
        for outcome in outcomes
        if outcome.result == "accepted" and outcome.user_id == user_id
    ]
    assert accepted
    assert all(outcome.confirmed_revision >= floor for outcome in accepted)
    state = (await _states([node_id], [user_id]))[(node_id, user_id)]
    assert (state.state, state.confirmed_revision >= floor) == ("applied", True)
    assert await _counter() >= floor
    assert any(str(node_id) in line and str(floor) in line and "counter" in line for line in warnings.lines)

    later = await _assign(user_id, await _level(fleet, 20))
    await speed_push.push_entries(later)

    assert later[0].revision > floor
    assert [replace_all for _, replace_all, _ in node.requests] == [False, True, False]
    assert node.model.enforced()[str(user_id)] == (20_000_000, 0)
    state = (await _states([node_id], [user_id]))[(node_id, user_id)]
    assert (state.state, state.confirmed_revision) == ("applied", later[0].revision)


async def _backup(user_ids, node_id):
    async with TestSession() as db:
        counter = await speed_crud.read_commit_revision(db)
        assignments = [
            (row.user_id, row.level_id, row.cap_revision)
            for row in (
                await db.execute(select(UserSpeedAssignment).where(UserSpeedAssignment.user_id.in_(user_ids)))
            ).scalars()
        ]
        statuses = [
            {column.key: getattr(row, column.key) for column in PerNodeCapStatus.__table__.columns}
            for row in (
                await db.execute(
                    select(PerNodeCapStatus).where(
                        PerNodeCapStatus.node_id == node_id, PerNodeCapStatus.user_id.in_(user_ids)
                    )
                )
            ).scalars()
        ]
    return counter, assignments, statuses


async def _restore(backup, user_ids, node_id) -> None:
    counter, assignments, statuses = backup
    async with TestSession() as db:
        await db.execute(update(SpeedCommitCounter).values(value=counter))
        await db.execute(delete(UserSpeedAssignment).where(UserSpeedAssignment.user_id.in_(user_ids)))
        await db.execute(
            delete(PerNodeCapStatus).where(PerNodeCapStatus.node_id == node_id, PerNodeCapStatus.user_id.in_(user_ids))
        )
        db.add_all(
            UserSpeedAssignment(user_id=user_id, level_id=level_id, cap_revision=revision)
            for user_id, level_id, revision in assignments
        )
        db.add_all(PerNodeCapStatus(**row) for row in statuses)
        await db.commit()


async def test_a_restored_backup_is_reconciled_by_the_healing_snapshot(fleet):
    users = await _users(fleet, 4)
    a, b, c, d = users
    (node_id,) = await _nodes(fleet, 1)
    node = SpeedNode()
    fleet.install({node_id: node})
    slow = await _level(fleet, 10)
    fast = await _level(fleet, 30)
    await _assign(a, slow)
    await _assign(b, slow)
    await speed_push.run_speed_reconcile()
    backup = await _backup(users, node_id)

    await speed_push.push_entries(await _assign(c, fast))
    await speed_push.push_entries(await _assign(a, fast))
    await speed_push.push_entries(await _assign(b, None))
    ours = {str(user_id) for user_id in users}
    assert {email: caps for email, caps in node.model.enforced().items() if email in ours} == {
        str(a): (30_000_000, 0),
        str(c): (30_000_000, 0),
    }

    await _restore(backup, users, node_id)
    await speed_push.push_entries(await _assign(d, slow))

    assert node.requests[-1][1] is True
    assert {email: caps for email, caps in node.model.enforced().items() if email in ours} == {
        str(a): (10_000_000, 0),
        str(b): (10_000_000, 0),
        str(d): (10_000_000, 0),
    }
    states = await _states([node_id], users)
    assert {user_id: states[(node_id, user_id)].state for user_id in (a, b, d)} == dict.fromkeys((a, b, d), "applied")
    assert (node_id, c) not in states


async def test_an_equal_revision_holding_other_caps_is_stale_and_healed_before_it_counts(fleet, monkeypatch):
    (user_id,) = await _users(fleet, 1)
    (node_id,) = await _nodes(fleet, 1)
    node = SpeedNode()
    fleet.install({node_id: node})
    fleet.reconciled(node_id)
    records = _spy_records(monkeypatch)
    collision = await _counter() + 1
    node.model.caps[str(user_id)] = (50_000_000, 0, collision, ())

    entries = await _assign(user_id, await _level(fleet, 10))
    assert entries[0].revision == collision
    await speed_push.push_entries(entries)

    assert [replace_all for _, replace_all, _ in node.requests] == [False, True]
    healing_revision = node.requests[1][2]
    assert healing_revision > collision
    assert node.model.enforced()[str(user_id)] == (10_000_000, 0)
    accepted = [
        outcome
        for _, outcomes in records
        for outcome in outcomes
        if outcome.user_id == user_id and outcome.result == "accepted"
    ]
    assert accepted
    assert all(outcome.confirmed_revision >= healing_revision for outcome in accepted)
    state = (await _states([node_id], [user_id]))[(node_id, user_id)]
    assert (state.state, state.confirmed_revision) == ("applied", healing_revision)


async def test_a_retry_after_a_lost_answer_is_applied_without_a_heal(fleet):
    (user_id,) = await _users(fleet, 1)
    (node_id,) = await _nodes(fleet, 1)
    node = SpeedNode()
    node.lose_responses = 1
    fleet.install({node_id: node})
    fleet.reconciled(node_id)
    entries = await _assign(user_id, await _level(fleet, 10))
    sent = [(str(user_id), 10_000_000, 0, entries[0].revision)]

    await speed_push.push_entries(entries)

    lost = (await _states([node_id], [user_id]))[(node_id, user_id)]
    assert (lost.state, lost.confirmed_revision) == ("not_applied", 0)
    assert node.model.enforced()[str(user_id)] == (10_000_000, 0)

    await speed_push.run_speed_reconcile()

    assert node.requests == [(sent, False, 0), (sent, False, 0)]
    landed = (await _states([node_id], [user_id]))[(node_id, user_id)]
    assert (landed.state, landed.confirmed_revision) == ("applied", entries[0].revision)
    assert node_id not in speed_push._state.heal_due


async def test_an_older_answer_with_the_same_cap_never_counts_as_applied(fleet):
    (user_id,) = await _users(fleet, 1)
    (node_id,) = await _nodes(fleet, 1)
    node = SpeedNode()
    fleet.install({node_id: node})
    fleet.reconciled(node_id)
    older = await _assign(user_id, await _level(fleet, 10))
    newer = await _assign(user_id, await _level(fleet, 10))
    assert (older[0].down_bps, older[0].up_bps) == (newer[0].down_bps, newer[0].up_bps)
    assert older[0].revision < newer[0].revision

    await speed_push.push_entries(older)

    early = (await _states([node_id], [user_id]))[(node_id, user_id)]
    assert early.state == "not_applied"
    assert early.confirmed_revision == older[0].revision
    assert early.confirmed_revision < newer[0].revision
    assert [replace_all for _, replace_all, _ in node.requests] == [False]

    await speed_push.push_entries(newer)

    landed = (await _states([node_id], [user_id]))[(node_id, user_id)]
    assert (landed.state, landed.confirmed_revision) == ("applied", newer[0].revision)


async def test_out_of_order_diffs_count_only_the_newer_one_and_leave_other_users_alone(fleet, monkeypatch):
    other, user_id = await _users(fleet, 2)
    (node_id,) = await _nodes(fleet, 1)
    node = SpeedNode()
    fleet.install({node_id: node})
    fleet.reconciled(node_id)
    slow = await _level(fleet, 10)
    fast = await _level(fleet, 20)
    await speed_push.push_entries(await _assign(other, slow))
    older = await _assign(user_id, slow)
    newer = await _assign(user_id, fast)
    records = _spy_records(monkeypatch)

    await speed_push.push_entries(newer)
    await speed_push.push_entries(older)

    assert node.requests[2][0] == [(str(user_id), 10_000_000, 0, older[0].revision)]
    assert node.model.enforced()[str(user_id)] == (20_000_000, 0)
    outcomes = [outcome for _, batch in records for outcome in batch]
    assert not [
        outcome
        for outcome in outcomes
        if outcome.user_id == user_id and outcome.entry.revision == older[0].revision and outcome.result == "accepted"
    ]
    assert not [outcome for outcome in outcomes if outcome.user_id == other and outcome.result != "accepted"]
    states = await _states([node_id], [other, user_id])
    assert states[(node_id, user_id)].state == "applied"
    assert states[(node_id, user_id)].confirmed_revision >= newer[0].revision
    assert states[(node_id, other)].state == "applied"


async def test_a_node_that_answers_nothing_leaves_the_cap_not_applied_and_it_lands_on_retry(fleet):
    (user_id,) = await _users(fleet, 1)
    (node_id,) = await _nodes(fleet, 1)
    node = SpeedNode()
    node.answer_nothing = 1
    fleet.install({node_id: node})
    fleet.reconciled(node_id)
    entries = await _assign(user_id, await _level(fleet, 10))
    sent = [(str(user_id), 10_000_000, 0, entries[0].revision)]

    await speed_push.push_entries(entries)

    silent = (await _states([node_id], [user_id]))[(node_id, user_id)]
    assert (silent.state, silent.confirmed_revision) == ("not_applied", 0)
    assert silent.next_attempt_at is None

    await speed_push.run_speed_reconcile()

    assert node.requests == [(sent, False, 0), (sent, False, 0)]
    landed = (await _states([node_id], [user_id]))[(node_id, user_id)]
    assert (landed.state, landed.confirmed_revision) == ("applied", entries[0].revision)


async def _read_counter() -> int:
    async with TestSession() as db:
        return await speed_crud.read_commit_revision(db)


async def test_a_push_run_on_another_loop_leaves_the_shared_test_connection_usable_here(fleet, monkeypatch):
    use_speed_db(monkeypatch, GetTestDB, test_engine)
    (user_id,) = await _users(fleet, 1)
    node_ids = await _nodes(fleet, 3)
    monkeypatch.setattr(node_manager, "_nodes", {node_id: SpeedNode() for node_id in node_ids})
    entries = await _assign(user_id, await _level(fleet, 10))

    await asyncio.to_thread(asyncio.run, speed_push.push_entries(entries))

    states = await _states(node_ids, [user_id])
    assert [states[(node_id, user_id)].state for node_id in node_ids] == ["applied"] * 3
    counters = await asyncio.gather(*(_read_counter() for _ in range(4)))
    assert len(set(counters)) == 1
