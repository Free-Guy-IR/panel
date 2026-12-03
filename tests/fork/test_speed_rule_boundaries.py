import asyncio
import contextlib
import logging
from datetime import UTC

import pytest
from PasarGuardNodeBridge import NodeAPIError
from sqlalchemy import event, update

from app.db.crud.user import get_user_by_id
from app.fork.crud import speed as speed_crud, speed_rules as rules_crud
from app.fork.models.speed_rules import SpeedRule
from app.fork.operation import speed_push
from app.node import sync as node_sync
from app.node.user import node_payload_signature
from tests.api import TestSession
from tests.fork.speed_helpers import (
    MBIT,
    RuleWorld,
    SpeedNode,
    bump_counter,
    group_cap_applied,
    group_cap_revisions,
    local_instant,
    read_counter,
    read_marker,
    read_rule,
    rule_draft,
)

WINDOW = ("08:00", "01:00")
BEFORE = local_instant(2026, 12, 2, 7, 59)
OPENING = local_instant(2026, 12, 2, 8, 0)
CLOSING = local_instant(2026, 12, 3, 1, 0)


@pytest.fixture
async def world(fleet):
    holder = RuleWorld(fleet)
    await bump_counter()
    yield holder
    await holder.close()


def _aware(value):
    return value if value is None or value.tzinfo else value.replace(tzinfo=UTC)


async def _round(instant):
    summary = await rules_crud.refresh(instant)
    await speed_push.run_speed_reconcile()
    return summary


def _forget(nodes) -> None:
    for node in nodes.values():
        node.requests.clear()


@contextlib.contextmanager
def _statements():
    from app.jobs import record_usages

    engine = record_usages.engine.sync_engine
    seen: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        seen.append(" ".join(statement.split()))

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


async def _applied(node_ids, user_ids) -> list[bool]:
    return [await group_cap_applied(node_id, user_id) for node_id in node_ids for user_id in user_ids]


def _enforced(node, emails) -> dict:
    held = node.model.enforced()
    return {email: held.get(email) for email in emails}


async def test_each_boundary_is_one_step_one_restamp_update_and_one_snapshot_per_node(world):
    group = await world.group()
    members = await world.users(30, group)
    emails = {str(user_id) for user_id in members}
    node_ids = await world.nodes(2)
    nodes = {node_id: SpeedNode() for node_id in node_ids}
    world.fleet.install(nodes)
    level = await world.level(20)
    rule_id = await world.rule(rule_draft(level.id, [group], window=WINDOW), BEFORE)
    await _round(BEFORE)
    _forget(nodes)

    for instant, active, expected in ((OPENING, True, (20 * MBIT, 0)), (CLOSING, False, None)):
        before = await read_counter()
        with _statements() as seen:
            summary = await rules_crud.refresh(instant)

        revision = await read_counter()
        assert revision == before + 1 == summary.revision
        assert (summary.toggled_rule_ids, summary.users_restamped, summary.fanned_out) == ((rule_id,), 30, True)
        assert len([statement for statement in seen if statement.startswith("UPDATE fork_user_speed_group_cap")]) == 1
        assert await group_cap_revisions(members) == {user_id: revision for user_id in members}
        assert await read_marker() == revision
        rule = await read_rule(rule_id)
        assert (rule.active, rule.state_revision, _aware(rule.active_changed_at)) == (active, revision, instant)
        assert not any(await _applied(node_ids, members))

        await speed_push.run_speed_reconcile()

        for node in nodes.values():
            assert len(node.requests) == 1
            entries, replace_all, snapshot_revision = node.requests[0]
            assert replace_all is True
            assert snapshot_revision >= revision
            sent = {email: (down, up, sent_revision) for email, down, up, sent_revision in entries if email in emails}
            assert sent == ({email: (*expected, revision) for email in emails} if expected else {})
            assert _enforced(node, emails) == {email: expected for email in emails}
        assert all(await _applied(node_ids, members))
        _forget(nodes)
        await speed_push.run_speed_reconcile()
        assert all(not node.requests for node in nodes.values())


async def test_a_node_unreachable_at_a_boundary_stays_not_applied_backs_off_and_is_applied_once_it_answers(world):
    group = await world.group()
    members = await world.users(3, group)
    emails = {str(user_id) for user_id in members}
    reachable_id, unreachable_id = await world.nodes(2)
    reachable, unreachable = SpeedNode(), SpeedNode()
    world.fleet.install({reachable_id: reachable, unreachable_id: unreachable})
    level = await world.level(20)
    await world.rule(rule_draft(level.id, [group], window=WINDOW), OPENING)
    await _round(OPENING)
    assert _enforced(unreachable, emails) == {email: (20 * MBIT, 0) for email in emails}
    unreachable.error = NodeAPIError(-1, "Request timed out")

    await _round(CLOSING)

    assert all(await _applied([reachable_id], members))
    assert not any(await _applied([unreachable_id], members))
    assert _enforced(reachable, emails) == {email: None for email in emails}
    assert _enforced(unreachable, emails) == {email: (20 * MBIT, 0) for email in emails}
    unreachable.requests.clear()

    await speed_push.run_speed_reconcile()

    assert speed_push._state.backing_off(unreachable_id)
    assert unreachable.requests == []
    assert not any(await _applied([unreachable_id], members))

    unreachable.error = None
    world.fleet.advance(speed_crud.BACKOFF_BASE_SECONDS)
    await speed_push.run_speed_reconcile()

    assert [replace_all for _entries, replace_all, _snapshot in unreachable.requests] == [True]
    assert all(await _applied([unreachable_id], members))
    assert _enforced(unreachable, emails) == {email: None for email in emails}


def _sample_every_commit(monkeypatch, nodes, emails, samples) -> None:
    from app.jobs import record_usages

    real = record_usages.run_in_retried_transaction

    async def sampled(operation, *args, **kwargs):
        result = await real(operation, *args, **kwargs)
        for node_id, node in nodes.items():
            async with TestSession() as db:
                revision, entries = await speed_crud.speed_snapshot(db, node_id)
            node.model.replace_all(
                [(entry.email, entry.down_bps, entry.up_bps, entry.revision, entry.inbound_tags) for entry in entries],
                revision,
            )
            samples.append(_enforced(node, emails))
        return result

    monkeypatch.setattr(record_usages, "run_in_retried_transaction", sampled)


async def test_adjacent_windows_switch_in_one_transaction_and_the_member_is_never_uncapped(world, monkeypatch):
    group = await world.group()
    members = await world.users(3, group)
    emails = {str(user_id) for user_id in members}
    node_ids = await world.nodes(2)
    nodes = {node_id: SpeedNode() for node_id in node_ids}
    world.fleet.install(nodes)
    day, night = await world.level(50), await world.level(20)
    evening = local_instant(2026, 12, 2, 23, 0)
    morning = local_instant(2026, 12, 3, 8, 0)
    await world.rule(rule_draft(day.id, [group], window=("08:00", "01:00")), evening)
    await world.rule(rule_draft(night.id, [group], window=("01:00", "08:00")), evening)
    await _round(evening)
    assert all(_enforced(node, emails) == {email: (50 * MBIT, 0) for email in emails} for node in nodes.values())
    samples: list[dict] = []
    _sample_every_commit(monkeypatch, nodes, emails, samples)
    before = await read_counter()

    await _round(CLOSING)

    assert await read_counter() == before + 1
    assert all(_enforced(node, emails) == {email: (20 * MBIT, 0) for email in emails} for node in nodes.values())

    await _round(morning)

    assert await read_counter() == before + 2
    assert all(_enforced(node, emails) == {email: (50 * MBIT, 0) for email in emails} for node in nodes.values())
    assert samples
    assert all(held is not None for sample in samples for held in sample.values())


async def test_a_state_left_stale_by_a_stopped_panel_is_fixed_by_the_first_refresh_in_one_step(world):
    group = await world.group()
    members = await world.users(3, group)
    emails = {str(user_id) for user_id in members}
    (node_id,) = await world.nodes(1)
    node = SpeedNode()
    world.fleet.install({node_id: node})
    level = await world.level(20)
    early = local_instant(2026, 12, 2, 7, 0)
    rule_id = await world.rule(rule_draft(level.id, [group], window=WINDOW), early)
    await _round(early)
    world.fleet.monkeypatch.setattr(speed_push, "_state", speed_push.DeliveryState())
    before = await read_counter()

    summary = await _round(local_instant(2026, 12, 2, 9, 30))

    assert await read_counter() == before + 1
    assert summary.toggled_rule_ids == (rule_id,)
    assert (await read_rule(rule_id)).active is True
    assert _enforced(node, emails) == {email: (20 * MBIT, 0) for email in emails}


async def test_two_boundaries_missed_over_three_hours_give_one_step_and_the_state_of_now(world):
    group = await world.group()
    members = await world.users(2, group)
    emails = {str(user_id) for user_id in members}
    (node_id,) = await world.nodes(1)
    node = SpeedNode()
    world.fleet.install({node_id: node})
    fifty, twenty, ten = await world.level(50), await world.level(20), await world.level(10)
    nine = local_instant(2026, 12, 2, 9, 0)
    starts_later = await world.rule(rule_draft(fifty.id, [group], window=("10:00", "14:00")), nine)
    ends_earlier = await world.rule(rule_draft(twenty.id, [group], window=("08:00", "11:00")), nine)
    await world.rule(rule_draft(ten.id, [group], window=("10:00", "11:00")), nine)
    await _round(nine)
    assert _enforced(node, emails) == {email: (20 * MBIT, 0) for email in emails}
    before = await read_counter()

    summary = await _round(local_instant(2026, 12, 2, 12, 0))

    assert await read_counter() == before + 1
    assert set(summary.toggled_rule_ids) == {starts_later, ends_earlier}
    assert _enforced(node, emails) == {email: (50 * MBIT, 0) for email in emails}


class Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


async def test_a_zone_that_stops_loading_keeps_the_stored_state_and_warns_once(world):
    group = await world.group()
    await world.users(2, group)
    level = await world.level(20)
    rule_id = await world.rule(rule_draft(level.id, [group], window=WINDOW), OPENING)
    async with TestSession() as db:
        await db.execute(update(SpeedRule).where(SpeedRule.id == rule_id).values(timezone="Mars/Olympus"))
        await db.commit()
    lines = Lines()
    rules_crud.logger.addHandler(lines)
    before = await read_counter()
    try:
        first = await rules_crud.refresh(local_instant(2026, 12, 3, 1, 30))
        second = await rules_crud.refresh(local_instant(2026, 12, 3, 1, 31))
    finally:
        rules_crud.logger.removeHandler(lines)

    assert (first.revision, second.revision) == (None, None)
    assert await read_counter() == before
    assert (await read_rule(rule_id)).active is True
    warned = [record for record in lines.records if f"speed rule {rule_id} " in record.getMessage()]
    assert [record.levelno for record in warned] == [logging.WARNING]
    assert "Mars/Olympus" in warned[0].getMessage()


async def test_a_boundary_sends_no_user_sync_and_keeps_every_member_payload_identical(world, monkeypatch):
    dispatched: list[str] = []

    async def one(proto_user):
        dispatched.append(proto_user.email)

    async def many(proto_users, *, await_dispatch=False):
        dispatched.extend(proto_user.email for proto_user in proto_users)

    monkeypatch.setattr(node_sync, "_dispatch_user_update", one)
    monkeypatch.setattr(node_sync, "_dispatch_users_update", many)
    group = await world.group()
    members = await world.users(3, group)
    (node_id,) = await world.nodes(1)
    world.fleet.install({node_id: SpeedNode()})
    level = await world.level(20)
    await world.rule(rule_draft(level.id, [group], window=WINDOW), BEFORE)

    async def signatures():
        async with TestSession() as db:
            return {user_id: await node_payload_signature(await get_user_by_id(db, user_id)) for user_id in members}

    before = await signatures()
    await _round(BEFORE)
    await _round(OPENING)
    await _round(CLOSING)

    assert await signatures() == before
    assert dispatched == []


async def test_a_refresh_whose_clock_was_read_before_a_rule_write_never_reverts_that_write(world):
    group = await world.group()
    members = await world.users(3, group)
    emails = {str(user_id) for user_id in members}
    (node_id,) = await world.nodes(1)
    node = SpeedNode()
    world.fleet.install({node_id: node})
    level = await world.level(20)
    database = speed_push._state.database
    await database.acquire()
    try:
        stale = asyncio.create_task(rules_crud.refresh(local_instant(2026, 12, 2, 7, 59, 58)))
        await asyncio.sleep(0.05)
        rule_id = await world.rule(rule_draft(level.id, [group], window=WINDOW), local_instant(2026, 12, 2, 8, 0, 2))
        created = await read_counter()
    finally:
        database.release()

    summary = await stale

    assert summary.revision is None
    assert await read_counter() == created
    assert (await read_rule(rule_id)).active is True

    await _round(local_instant(2026, 12, 2, 8, 0, 5))

    assert await read_counter() == created
    assert _enforced(node, emails) == {email: (20 * MBIT, 0) for email in emails}


async def test_two_leaders_whose_clocks_straddle_a_boundary_switch_the_rule_once(world):
    group = await world.group()
    members = await world.users(2, group)
    level = await world.level(20)
    rule_id = await world.rule(rule_draft(level.id, [group], window=WINDOW), BEFORE)
    before = await read_counter()

    later = await rules_crud.refresh(local_instant(2026, 12, 2, 8, 0, 1))
    earlier = await rules_crud.refresh(local_instant(2026, 12, 2, 7, 59, 59))

    assert later.toggled_rule_ids == (rule_id,)
    assert earlier.revision is None
    assert await read_counter() == before + 1 == later.revision
    assert (await read_rule(rule_id)).active is True
    assert await group_cap_revisions(members) == {user_id: later.revision for user_id in members}
