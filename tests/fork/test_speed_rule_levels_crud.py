from sqlalchemy import select

from app.fork.crud import speed as speed_crud
from app.fork.models.speed import CapState, PerNodeCapStatus, UserSpeedAssignment
from app.fork.operation import speed_push
from app.fork.speed_wire import PushPlan
from tests.api import TestSession
from tests.fork.speed_helpers import SpeedNode, seed_members
from tests.fork.test_speed_rule_source_switch import MBIT, assign, group_cap, read_marker, seeds

__all__ = ["seeds"]


async def counter() -> int:
    async with TestSession() as db:
        return await speed_crud.read_commit_revision(db)


async def edit_caps(level_id: int, down_mbps: int, up_mbps: int | None = None):
    async with TestSession() as db:
        await speed_crud.lock_commit_counter(db)
        edited = await speed_crud.get_level(db, level_id, for_update=True)
        edited.down_mbps = down_mbps
        edited.up_mbps = up_mbps
        await db.flush()
        plans, fanned_out = await speed_crud.restamp_level(db, edited)
        await db.commit()
    return plans, fanned_out


async def personal_revision(user_id: int) -> int | None:
    async with TestSession() as db:
        found = await db.execute(select(UserSpeedAssignment.cap_revision).where(UserSpeedAssignment.user_id == user_id))
        return found.scalar()


async def test_a_caps_edit_restamps_personal_assignees_and_rule_members_at_one_revision_and_fans_out_once(seeds):
    assignee, member, overridden, elsewhere = await seeds.users(4)
    level = await seeds.level(20)
    other_level = await seeds.level(30)
    rule_id = await seeds.rule(level)
    other_rule = await seeds.rule(other_level)
    await assign(assignee, level)
    (kept,) = await assign(overridden, other_level)
    await seed_members(rule_id, [member, overridden])
    untouched = await seed_members(other_rule, [elsewhere])
    before = await counter()

    plans, fanned_out = await edit_caps(level.id, 25, 5)

    revision = await counter()
    assert revision == before + 1
    assert fanned_out is True
    assert await read_marker() == revision
    assert all(isinstance(plan, PushPlan) for plan in plans)
    assert [(plan.email, plan.down_bps, plan.up_bps, plan.revision) for plan in plans] == [
        (str(assignee), 25 * MBIT, 5 * MBIT, revision)
    ]
    assert await personal_revision(assignee) == revision
    assert await group_cap(member) == revision
    assert await group_cap(overridden) is None
    assert await personal_revision(overridden) == kept.revision
    assert await group_cap(elsewhere) == untouched


async def test_a_level_used_only_by_personal_levels_takes_one_step_and_does_not_fan_out(seeds):
    (assignee,) = await seeds.users(1)
    level = await seeds.level(20)
    await assign(assignee, level)
    marker = await read_marker()
    before = await counter()

    plans, fanned_out = await edit_caps(level.id, 40)

    assert (len(plans), fanned_out) == (1, False)
    assert await counter() == before + 1
    assert await read_marker() == marker
    assert await personal_revision(assignee) == before + 1


async def test_a_level_used_only_by_rules_restamps_the_members_and_returns_no_plans(seeds):
    members = await seeds.users(3)
    level = await seeds.level(20)
    rule_id = await seeds.rule(level, active=False)
    await seed_members(rule_id, members)
    before = await counter()

    plans, fanned_out = await edit_caps(level.id, 15)

    assert (plans, fanned_out) == ([], True)
    assert await counter() == before + 1
    assert await read_marker() == before + 1
    assert [await group_cap(user_id) for user_id in members] == [before + 1] * 3


async def test_a_level_nobody_reaches_takes_no_counter_step(seeds):
    (overridden,) = await seeds.users(1)
    unused = await seeds.level(20)
    only_overridden_members = await seeds.level(30)
    rule_id = await seeds.rule(only_overridden_members)
    await seed_members(rule_id, [overridden])
    await assign(overridden, await seeds.level(40))
    marker = await read_marker()
    before = await counter()

    assert await edit_caps(unused.id, 25) == ([], False)
    assert await edit_caps(only_overridden_members.id, 35) == ([], False)
    assert await counter() == before
    assert await read_marker() == marker


async def test_levels_with_counts_returns_the_users_and_the_rules_using_each_level(seeds):
    users = await seeds.users(3)
    shared = await seeds.level(20)
    rules_only = await seeds.level(30)
    users_only = await seeds.level(40)
    unused = await seeds.level(50)
    for user_id in users[:2]:
        await assign(user_id, shared)
    await assign(users[2], users_only)
    await seeds.rule(shared)
    await seeds.rule(rules_only)
    await seeds.rule(rules_only)

    async with TestSession() as db:
        counted = {
            level.id: (users_using, rules_using)
            for level, users_using, rules_using in await speed_crud.levels_with_counts(db)
        }
        rule_counts = [
            await speed_crud.level_rules_count(db, level.id) for level in (shared, rules_only, users_only, unused)
        ]

    assert [counted[level.id] for level in (shared, rules_only, users_only, unused)] == [(2, 1), (0, 2), (1, 0), (0, 0)]
    assert rule_counts == [1, 2, 0, 0]


async def test_restamped_rule_members_reach_every_node_in_one_snapshot_and_read_applied_after_it(seeds):
    members = await seeds.users(5)
    node_ids = await seeds.nodes(2)
    level = await seeds.level(20)
    rule_id = await seeds.rule(level)
    await seed_members(rule_id, members)
    nodes = {node_id: SpeedNode() for node_id in node_ids}
    seeds.fleet.install(nodes)
    await speed_push.run_speed_reconcile()
    for node in nodes.values():
        node.requests.clear()

    _plans, fanned_out = await edit_caps(level.id, 35)
    revision = await counter()
    await speed_push.run_speed_reconcile()
    await speed_push.run_speed_reconcile()

    assert fanned_out
    for node in nodes.values():
        assert len(node.requests) == 1
        entries, replace_all, snapshot_revision = node.requests[0]
        assert (replace_all, snapshot_revision >= revision) == (True, True)
        sent = {email: (down, revision_sent) for email, down, _up, revision_sent in entries}
        assert {sent[str(user_id)] for user_id in members} == {(35 * MBIT, revision)}
    async with TestSession() as db:
        rows = (
            await db.execute(
                select(PerNodeCapStatus).where(
                    PerNodeCapStatus.node_id.in_(node_ids), PerNodeCapStatus.user_id.in_(members)
                )
            )
        ).scalars()
        states = {(row.node_id, row.user_id): (row.state, row.confirmed_revision >= revision) for row in rows}
    assert states == {(node_id, user_id): (CapState.applied, True) for node_id in node_ids for user_id in members}
