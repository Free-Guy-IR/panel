import pytest
from sqlalchemy import select

from app.fork.crud import speed as speed_crud, speed_rules as rules_crud
from app.fork.models.speed import CapState, PerNodeCapStatus
from app.fork.operation import speed_push
from tests.api import TestSession
from tests.api.helpers import unique_name
from tests.fork.speed_helpers import (
    SpeedNode,
    drop_rules,
    raise_marker,
    restamp_group_caps,
    seed_members,
    seed_nodes,
    seed_rule,
    seed_users,
)


@pytest.fixture
async def ruled(fleet):
    rule_ids: list[int] = []
    yield fleet, rule_ids
    await drop_rules(rule_ids)


async def _ruled_members(fleet, rule_ids, count: int, node_count: int, down: int = 30):
    users = await seed_users(count)
    fleet.user_ids.extend(users)
    nodes = await seed_nodes(node_count)
    fleet.node_ids.extend(nodes)
    async with TestSession() as db:
        level = await speed_crud.add_level(db, unique_name("fan"), down, None)
        await db.commit()
    fleet.level_ids.append(level.id)
    rule_id = await seed_rule(level.id)
    rule_ids.append(rule_id)
    revision = await seed_members(rule_id, users)
    return users, nodes, rule_id, revision


async def _marker() -> int:
    async with TestSession() as db:
        return await rules_crud.read_fanout(db)


def test_a_node_needs_a_snapshot_while_its_last_answered_snapshot_is_below_the_marker(monkeypatch):
    monkeypatch.setattr(speed_push, "monotonic", lambda: 1_000.0)
    state = speed_push.DeliveryState()
    state.mark_reconciled(3, True, 100)

    assert not state.needs_snapshot(3, 100)
    assert state.needs_snapshot(3, 101)
    state.mark_reconciled(3, True, 101)
    assert not state.needs_snapshot(3, 101)
    state.mark_reconciled(3, True, 50)
    assert not state.needs_snapshot(3, 101)


def test_a_backoff_keeps_precedence_over_the_marker(monkeypatch):
    clock = [1_000.0]
    monkeypatch.setattr(speed_push, "monotonic", lambda: clock[0])
    state = speed_push.DeliveryState()
    state.mark_reconciled(3, True, 100)
    state.snapshot_failed(3)

    assert not state.needs_snapshot(3, 500)
    clock[0] += speed_crud.BACKOFF_BASE_SECONDS
    assert state.needs_snapshot(3, 500)


async def test_the_marker_only_grows():
    async with TestSession() as db:
        await speed_crud.lock_commit_counter(db)
        older = await speed_crud.next_commit_revision(db)
        newer = await speed_crud.next_commit_revision(db)
        await db.commit()
    await raise_marker(newer)
    await raise_marker(older)
    assert await _marker() == newer


async def test_a_fanned_out_change_reaches_every_node_as_one_snapshot_and_no_per_user_diff(ruled):
    fleet, rule_ids = ruled
    users, nodes, _rule_id, _revision = await _ruled_members(fleet, rule_ids, 40, 3)
    speed_nodes = {node_id: SpeedNode() for node_id in nodes}
    fleet.install(speed_nodes)
    for node_id in nodes:
        speed_push._state.mark_reconciled(node_id, True, 0)
    await speed_push.run_speed_reconcile()
    for node in speed_nodes.values():
        node.requests.clear()

    restamped = await restamp_group_caps(users)
    await raise_marker(restamped)
    await speed_push.run_speed_reconcile()

    for node in speed_nodes.values():
        assert len(node.requests) == 1
        entries, replace_all, snapshot_revision = node.requests[0]
        assert replace_all is True
        assert snapshot_revision >= restamped
        sent = {email: revision for email, _down, _up, revision in entries}
        assert {str(user_id) for user_id in users} <= set(sent)
        assert {sent[str(user_id)] for user_id in users} == {restamped}

    await speed_push.run_speed_reconcile()
    for node in speed_nodes.values():
        assert len(node.requests) == 1
    async with TestSession() as db:
        rows = (
            await db.execute(
                select(PerNodeCapStatus).where(PerNodeCapStatus.node_id.in_(nodes), PerNodeCapStatus.user_id.in_(users))
            )
        ).scalars()
        states = {(row.node_id, row.user_id): (row.state, row.confirmed_revision >= restamped) for row in rows}
    assert states == {(node_id, user_id): (CapState.applied, True) for node_id in nodes for user_id in users}


async def test_the_marker_is_read_once_per_round_whatever_the_number_of_nodes(ruled, monkeypatch):
    fleet, rule_ids = ruled
    _users, nodes, _rule_id, revision = await _ruled_members(fleet, rule_ids, 2, 4)
    fleet.install({node_id: SpeedNode() for node_id in nodes})
    reads: list[int] = []
    real = rules_crud.read_fanout

    async def counted(db):
        value = await real(db)
        reads.append(value)
        return value

    monkeypatch.setattr(rules_crud, "read_fanout", counted)
    await raise_marker(revision)
    await speed_push.run_speed_reconcile()

    assert len(reads) == 1


async def test_a_marker_written_only_to_the_database_is_honoured_by_the_leader(ruled):
    fleet, rule_ids = ruled
    users, nodes, _rule_id, _revision = await _ruled_members(fleet, rule_ids, 3, 2)
    speed_nodes = {node_id: SpeedNode() for node_id in nodes}
    fleet.install(speed_nodes)
    await speed_push.run_speed_reconcile()
    for node in speed_nodes.values():
        node.requests.clear()
    assert speed_push._state.requested == set()

    restamped = await restamp_group_caps(users)
    async with TestSession() as db:
        await rules_crud.raise_fanout(db, restamped)
        await db.commit()
    await speed_push.run_speed_reconcile()

    assert [node.requests[0][1] for node in speed_nodes.values()] == [True, True]


async def test_an_unsupported_node_records_the_snapshot_so_the_marker_does_not_resend_every_round(ruled):
    fleet, rule_ids = ruled
    users, (node_id,), _rule_id, _revision = await _ruled_members(fleet, rule_ids, 2, 1)
    node = SpeedNode(supported=False)
    fleet.install({node_id: node})
    restamped = await restamp_group_caps(users)
    await raise_marker(restamped)

    await speed_push.run_speed_reconcile()
    first = speed_push._state.snapshot_revision[node_id]
    await speed_push.run_speed_reconcile()

    assert first >= restamped
    assert speed_push._state.known_unsupported(node_id)
    assert not speed_push._state.needs_snapshot(node_id, restamped)
