import pytest
from sqlalchemy import delete, select

from app.fork.crud import speed as speed_crud
from app.fork.models.speed import CapState, PerNodeCapStatus, UserSpeedAssignment
from app.fork.models.speed_rules import UserSpeedGroupCap
from app.fork.operation import speed_push
from tests.api import TestSession
from tests.api.helpers import unique_name
from tests.fork.speed_helpers import (
    NodeModel,
    SpeedNode,
    drop_groups,
    drop_rules,
    restamp_group_caps,
    seed_members,
    seed_nodes,
    seed_rule,
    seed_users,
)

MBIT = 1_000_000


class Seeds:
    def __init__(self, fleet):
        self.fleet = fleet
        self.rule_ids: list[int] = []
        self.group_ids: list[int] = []

    async def users(self, count: int) -> list[int]:
        ids = await seed_users(count)
        self.fleet.user_ids.extend(ids)
        return ids

    async def nodes(self, count: int) -> list[int]:
        ids = await seed_nodes(count)
        self.fleet.node_ids.extend(ids)
        return ids

    async def level(self, down: int, up: int | None = None):
        async with TestSession() as db:
            level = await speed_crud.add_level(db, unique_name("rl"), down, up)
            await db.commit()
        self.fleet.level_ids.append(level.id)
        return level

    async def rule(self, level, **options) -> int:
        rule_id = await seed_rule(level.id, **options)
        self.rule_ids.append(rule_id)
        return rule_id


@pytest.fixture
async def seeds(fleet):
    holder = Seeds(fleet)
    yield holder
    await drop_rules(holder.rule_ids)
    await drop_groups(holder.group_ids)


async def _assign(user_id: int, level, scope=speed_crud.EVERYWHERE):
    async with TestSession() as db:
        entries = await speed_crud.assign_level(db, user_id, level, scope)
        await db.commit()
    return entries


async def _snapshot(node_id: int):
    async with TestSession() as db:
        return await speed_crud.speed_snapshot(db, node_id)


async def _pending(node_id: int, fleet):
    async with TestSession() as db:
        return await speed_crud.pending_for_node(db, node_id, fleet.clock, 1000)


def _by_email(entries):
    return {entry.email: (entry.down_bps, entry.up_bps, entry.revision, entry.inbound_tags) for entry in entries}


async def _state(node_id: int, user_id: int):
    async with TestSession() as db:
        return (
            await db.execute(
                select(PerNodeCapStatus).where(PerNodeCapStatus.node_id == node_id, PerNodeCapStatus.user_id == user_id)
            )
        ).scalar_one_or_none()


async def test_a_snapshot_lists_personal_caps_and_the_merged_caps_of_live_covering_rules(seeds):
    personal, both_rules, one_rule = await seeds.users(3)
    near, far = await seeds.nodes(2)
    fifty, twenty, ten, five, thirty = (
        await seeds.level(50),
        await seeds.level(20, 4),
        await seeds.level(10),
        await seeds.level(5),
        await seeds.level(30),
    )
    canada = await seeds.rule(fifty, node_ids=[near], tags=["vmess-xhttp-canada"])
    everywhere = await seeds.rule(twenty)
    asleep = await seeds.rule(ten, active=False)
    paused = await seeds.rule(five, enabled=False)
    await _assign(personal, thirty)
    first = await seed_members(canada, [both_rules, one_rule])
    second = await seed_members(everywhere, [both_rules])
    third = await seed_members(asleep, [one_rule])
    fourth = await seed_members(paused, [one_rule])

    counter, near_entries = await _snapshot(near)
    listed = _by_email(near_entries)
    assert counter >= fourth > third > second > first
    assert listed[str(personal)][:2] == (30 * MBIT, 0)
    assert listed[str(both_rules)] == (20 * MBIT, 4 * MBIT, second, ())
    assert listed[str(one_rule)] == (50 * MBIT, 0, fourth, ("vmess-xhttp-canada",))

    _counter, far_entries = await _snapshot(far)
    listed = _by_email(far_entries)
    assert listed[str(both_rules)] == (20 * MBIT, 4 * MBIT, second, ())
    assert str(one_rule) not in listed
    assert str(personal) in listed


async def test_a_user_with_both_rows_is_listed_with_the_personal_cap(seeds):
    (user_id,) = await seeds.users(1)
    (node_id,) = await seeds.nodes(1)
    rule = await seeds.rule(await seeds.level(20))
    await _assign(user_id, await seeds.level(80))
    async with TestSession() as db:
        db.add(UserSpeedGroupCap(user_id=user_id, cap_revision=1))
        await db.commit()
    await seed_members(rule, [user_id])

    _counter, entries = await _snapshot(node_id)
    assert next(entry for entry in entries if entry.email == str(user_id)).down_bps == 80 * MBIT
    assert len([entry for entry in entries if entry.email == str(user_id)]) == 1
    async with TestSession() as db:
        await db.execute(delete(UserSpeedGroupCap).where(UserSpeedGroupCap.user_id == user_id))
        await db.commit()


async def test_pending_sends_new_and_behind_group_users_and_a_clear_where_no_live_rule_covers(seeds):
    fresh, behind, uncovered, confirmed = await seeds.users(4)
    near, far = await seeds.nodes(2)
    rule = await seeds.rule(await seeds.level(25), node_ids=[near])
    revision = await seed_members(rule, [fresh, behind, uncovered, confirmed])
    async with TestSession() as db:
        db.add_all(
            [
                PerNodeCapStatus(
                    node_id=near, user_id=behind, state=CapState.applied, revision=1, confirmed_revision=1
                ),
                PerNodeCapStatus(
                    node_id=far, user_id=uncovered, state=CapState.applied, revision=1, confirmed_revision=1
                ),
                PerNodeCapStatus(
                    node_id=near,
                    user_id=confirmed,
                    state=CapState.applied,
                    revision=revision,
                    confirmed_revision=revision,
                ),
            ]
        )
        await db.commit()

    near_pending = _by_email(await _pending(near, seeds.fleet))
    assert near_pending[str(fresh)] == (25 * MBIT, 0, revision, ())
    assert near_pending[str(behind)] == (25 * MBIT, 0, revision, ())
    assert near_pending[str(uncovered)] == (25 * MBIT, 0, revision, ())
    assert str(confirmed) not in near_pending

    far_pending = _by_email(await _pending(far, seeds.fleet))
    assert far_pending == {str(uncovered): (0, 0, revision, ())}


async def test_cap_revisions_return_the_effective_revision_of_each_source(seeds):
    personal, grouped, neither = await seeds.users(3)
    rule = await seeds.rule(await seeds.level(15))
    entries = await _assign(personal, await seeds.level(45))
    revision = await seed_members(rule, [grouped])

    async with TestSession() as db:
        found = await speed_crud.cap_revisions(db, [personal, grouped, neither])
    assert found == {personal: entries[0].revision, grouped: revision}


async def test_a_snapshot_answer_confirms_unlisted_users_whose_revision_it_covers_and_not_newer_ones(seeds):
    covered_elsewhere, changed_after = await seeds.users(2)
    near, far = await seeds.nodes(2)
    rule = await seeds.rule(await seeds.level(40), node_ids=[near])
    revision = await seed_members(rule, [covered_elsewhere, changed_after])
    async with TestSession() as db:
        for user_id in (covered_elsewhere, changed_after):
            db.add(
                PerNodeCapStatus(
                    node_id=far,
                    user_id=user_id,
                    state=CapState.not_applied,
                    revision=revision - 1,
                    confirmed_revision=revision - 1,
                    reason=speed_crud.REMOVAL_PENDING,
                )
            )
        await db.commit()

    model = NodeModel()
    far_node = SpeedNode(model=model)
    original = far_node.set_user_speeds
    later: list[int] = []

    async def answer_then_change(request, timeout=None):
        response = await original(request, timeout)
        later.append(await restamp_group_caps([changed_after]))
        return response

    far_node.set_user_speeds = answer_then_change
    seeds.fleet.install({far: far_node})
    async with TestSession() as db:
        snapshot_revision, entries = await speed_crud.speed_snapshot(db, far)

    assert await speed_push._replace_all(far, far_node, snapshot_revision, entries) == (
        speed_crud.DeliveryResult.accepted
    )

    kept = await _state(far, covered_elsewhere)
    assert (kept.state, kept.confirmed_revision, kept.reason) == (CapState.applied, snapshot_revision, None)
    behind = await _state(far, changed_after)
    assert later and later[0] > snapshot_revision
    assert behind.state == CapState.not_applied
    assert behind.confirmed_revision < later[0]


async def test_a_held_back_entry_is_never_confirmed_by_the_snapshot_that_could_not_carry_it(seeds, monkeypatch):
    (user_id,) = await seeds.users(1)
    (node_id,) = await seeds.nodes(1)
    rule = await seeds.rule(await seeds.level(40), tags=["vless-reality"])
    revision = await seed_members(rule, [user_id])
    async with TestSession() as db:
        db.add(
            PerNodeCapStatus(node_id=node_id, user_id=user_id, state=CapState.applied, revision=1, confirmed_revision=1)
        )
        await db.commit()
    monkeypatch.setattr(speed_push, "bridge_speaks_entry_points", lambda: False)
    node = SpeedNode()
    seeds.fleet.install({node_id: node})
    async with TestSession() as db:
        snapshot_revision, entries = await speed_crud.speed_snapshot(db, node_id)
    assert snapshot_revision >= revision

    await speed_push._replace_all(node_id, node, snapshot_revision, entries)

    held = await _state(node_id, user_id)
    assert held.state == CapState.not_supported
    assert held.confirmed_revision == 1


async def test_a_released_group_user_without_any_state_is_a_removal(seeds):
    (user_id,) = await seeds.users(1)
    (node_id,) = await seeds.nodes(1)
    async with TestSession() as db:
        db.add(
            PerNodeCapStatus(
                node_id=node_id,
                user_id=user_id,
                state=CapState.not_applied,
                revision=7,
                reason=speed_crud.REMOVAL_PENDING,
            )
        )
        await db.commit()
        assert (await db.get(UserSpeedAssignment, user_id)) is None

    assert _by_email(await _pending(node_id, seeds.fleet)) == {str(user_id): (0, 0, 7, ())}
