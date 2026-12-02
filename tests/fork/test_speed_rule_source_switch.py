from datetime import UTC, datetime as dt

import pytest
from sqlalchemy import select, update

from app.fork.crud import speed as speed_crud, speed_rules as rules_crud
from app.fork.models.speed import CapState, PerNodeCapStatus, UserSpeedAssignment, user_speed_nodes
from app.fork.models.speed_rules import FANOUT_ROW_ID, SpeedFanout, UserSpeedGroupCap
from app.fork.operation import speed_push
from app.fork.speed_wire import PushPlan, SpeedEntry
from tests.api import TestSession
from tests.api.helpers import unique_name
from tests.fork.speed_helpers import (
    SpeedNode,
    drop_rules,
    seed_members,
    seed_nodes,
    seed_rule,
    seed_users,
    set_rule_flags,
)

MBIT = 1_000_000
UNCAPPED = (0, 0, ())


class Seeds:
    def __init__(self, fleet):
        self.fleet = fleet
        self.rule_ids: list[int] = []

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
            level = await speed_crud.add_level(db, unique_name("sw"), down, up)
            await db.commit()
        self.fleet.level_ids.append(level.id)
        return level

    async def rule(self, level, **options) -> int:
        rule_id = await seed_rule(level.id, **options)
        self.rule_ids.append(rule_id)
        return rule_id

    async def forget_rules(self) -> None:
        await drop_rules(self.rule_ids)
        self.rule_ids.clear()


async def read_marker() -> int:
    async with TestSession() as db:
        return await rules_crud.read_fanout(db)


async def put_marker_back(revision: int) -> None:
    async with TestSession() as db:
        await db.execute(update(SpeedFanout).where(SpeedFanout.id == FANOUT_ROW_ID).values(revision=revision))
        await db.commit()


@pytest.fixture
async def seeds(fleet):
    marker = await read_marker()
    holder = Seeds(fleet)
    yield holder
    await holder.forget_rules()
    await put_marker_back(marker)


class WatchedNode(SpeedNode):
    def __init__(self, email: str):
        super().__init__()
        self.email = email
        self.samples: list[tuple[int, int, tuple[str, ...]]] = []
        self.stale: list[str] = []

    async def set_user_speeds(self, request, timeout=None):
        response = await super().set_user_speeds(request, timeout)
        self.samples.append(self.model.enforcing(self.email))
        if response is not None:
            self.stale.extend(response.stale)
        return response

    def forget_traffic(self) -> None:
        self.samples.clear()
        self.stale.clear()
        self.requests.clear()

    def snapshots(self) -> int:
        return sum(1 for _, replace_all, _ in self.requests if replace_all)


async def assign(user_id: int, level, scope=speed_crud.EVERYWHERE) -> list:
    async with TestSession() as db:
        plans = await speed_crud.assign_level(db, user_id, level, scope)
        await db.commit()
    return plans


async def statuses(node_ids, user_id: int) -> dict[int, PerNodeCapStatus]:
    async with TestSession() as db:
        rows = await db.execute(
            select(PerNodeCapStatus).where(
                PerNodeCapStatus.node_id.in_(list(node_ids)), PerNodeCapStatus.user_id == user_id
            )
        )
        return {row.node_id: row for row in rows.scalars()}


async def group_cap(user_id: int) -> int | None:
    async with TestSession() as db:
        found = await db.execute(select(UserSpeedGroupCap.cap_revision).where(UserSpeedGroupCap.user_id == user_id))
        return found.scalar()


async def personal(user_id: int) -> UserSpeedAssignment | None:
    async with TestSession() as db:
        return await db.get(UserSpeedAssignment, user_id)


async def personal_nodes(user_id: int) -> set[int]:
    async with TestSession() as db:
        found = await db.execute(select(user_speed_nodes.c.node_id).where(user_speed_nodes.c.user_id == user_id))
        return set(found.scalars())


async def view(user_id: int, now=None):
    async with TestSession() as db:
        return await speed_crud.user_cap_view(db, user_id, {}, now)


def shown(seen, node_ids) -> dict:
    return {node.node_id: node for node in seen.per_node if node.node_id in set(node_ids)}


async def watched_group_user(seeds, node_count: int, *, down: int = 20, **rule_options):
    (user_id,) = await seeds.users(1)
    node_ids = await seeds.nodes(node_count)
    rule_id = await seeds.rule(await seeds.level(down), **rule_options)
    revision = await seed_members(rule_id, [user_id])
    nodes = {node_id: WatchedNode(str(user_id)) for node_id in node_ids}
    seeds.fleet.install(nodes)
    await speed_push.run_speed_reconcile()
    return user_id, node_ids, nodes, rule_id, revision


async def test_a_personal_level_on_a_group_user_deletes_the_group_cap_and_replaces_the_rules_cap_without_a_gap(seeds):
    user_id, node_ids, nodes, _rule_id, group_revision = await watched_group_user(seeds, 2)
    email = str(user_id)
    for node in nodes.values():
        assert node.model.enforcing(email) == (20 * MBIT, 0, ())
        node.forget_traffic()

    plans = await assign(user_id, await seeds.level(50))

    (plan,) = plans
    assert isinstance(plan, PushPlan)
    revision = plan.revision
    assert revision > group_revision
    assert [plan.for_node(node_id) for node_id in node_ids] == [SpeedEntry(email, 50 * MBIT, 0, revision)] * 2
    assert await group_cap(user_id) is None
    assert (await personal(user_id)).cap_revision == revision

    await speed_push.push_entries(plans)
    await speed_push.run_speed_reconcile()

    for node in nodes.values():
        assert node.samples
        assert UNCAPPED not in node.samples
        assert node.model.enforcing(email) == (50 * MBIT, 0, ())
        assert (node.snapshots(), node.stale) == (0, [])
    assert speed_push._state.heal_due == {}
    rows = await statuses(node_ids, user_id)
    assert {node_id: (row.state, row.confirmed_revision) for node_id, row in rows.items()} == dict.fromkeys(
        node_ids, (CapState.applied, revision)
    )


async def test_a_personal_level_scoped_to_one_node_governs_the_user_on_every_node(seeds):
    user_id, (kept, lifted), nodes, _rule_id, _revision = await watched_group_user(seeds, 2)
    email = str(user_id)
    for node in nodes.values():
        node.forget_traffic()

    plans = await assign(user_id, await seeds.level(50), speed_crud.Scope(frozenset({kept}), ()))
    await speed_push.push_entries(plans)

    (plan,) = plans
    assert plan.for_node(lifted) == SpeedEntry(email, 0, 0, plan.revision)
    assert await group_cap(user_id) is None
    assert UNCAPPED not in nodes[kept].samples
    assert nodes[kept].model.enforcing(email) == (50 * MBIT, 0, ())
    assert nodes[lifted].model.enforcing(email) == UNCAPPED


async def test_a_clear_while_a_rule_is_active_falls_back_to_the_rule_at_the_clears_revision_and_never_a_bare_clear(
    seeds,
):
    user_id, node_ids, nodes, _rule_id, _revision = await watched_group_user(seeds, 2)
    email = str(user_id)
    personal_plans = await assign(user_id, await seeds.level(50), speed_crud.Scope(frozenset(node_ids), ("vmess",)))
    await speed_push.push_entries(personal_plans)
    personal_revision = personal_plans[0].revision
    for node in nodes.values():
        assert node.model.enforcing(email) == (50 * MBIT, 0, ("vmess",))
        node.forget_traffic()

    plans = await assign(user_id, None)

    (plan,) = plans
    revision = plan.revision
    assert revision > personal_revision
    assert await personal(user_id) is None
    assert await personal_nodes(user_id) == set()
    assert await group_cap(user_id) == revision
    rows = await statuses(node_ids, user_id)
    assert {
        node_id: (row.state, row.revision, row.reason, row.attempts, row.next_attempt_at, row.confirmed_revision)
        for node_id, row in rows.items()
    } == dict.fromkeys(node_ids, (CapState.not_applied, revision, None, 0, None, personal_revision))
    before = shown(await view(user_id), node_ids)
    assert {node_id: (node.state, node.reason) for node_id, node in before.items()} == dict.fromkeys(
        node_ids, (CapState.not_applied, speed_crud.NOT_CONFIRMED)
    )

    await speed_push.push_entries(plans)
    for node in nodes.values():
        assert node.samples == [(20 * MBIT, 0, ())]
    await speed_push.run_speed_reconcile()

    for node in nodes.values():
        assert UNCAPPED not in node.samples
        assert node.model.enforcing(email) == (20 * MBIT, 0, ())
        assert (node.snapshots(), node.stale) == (0, [])
    assert speed_push._state.heal_due == {}
    assert [plan.for_node(node_id) for node_id in node_ids] == [SpeedEntry(email, 20 * MBIT, 0, revision)] * 2
    after = shown(await view(user_id), node_ids)
    assert {node_id: (node.state, node.reason) for node_id, node in after.items()} == dict.fromkeys(
        node_ids, (CapState.applied, None)
    )


async def test_a_clear_keeps_the_cap_where_the_personal_level_was_and_lands_the_rule_on_its_other_nodes_in_one_push(
    seeds,
):
    (user_id,) = await seeds.users(1)
    email = str(user_id)
    was_personal, rule_only, neither = await seeds.nodes(3)
    rule_id = await seeds.rule(await seeds.level(20), node_ids=[was_personal, rule_only])
    await seed_members(rule_id, [user_id])
    nodes = {node_id: WatchedNode(email) for node_id in (was_personal, rule_only, neither)}
    seeds.fleet.install(nodes)
    await speed_push.run_speed_reconcile()
    await speed_push.push_entries(
        await assign(user_id, await seeds.level(50), speed_crud.Scope(frozenset({was_personal}), ()))
    )
    assert nodes[was_personal].model.enforcing(email) == (50 * MBIT, 0, ())
    assert nodes[rule_only].model.enforcing(email) == UNCAPPED
    for node in nodes.values():
        node.forget_traffic()

    plans = await assign(user_id, None)

    (plan,) = plans
    revision = plan.revision
    before = shown(await view(user_id), nodes)
    assert {node_id: (node.state, node.reason) for node_id, node in before.items()} == {
        was_personal: (CapState.not_applied, speed_crud.NOT_CONFIRMED),
        rule_only: (CapState.not_applied, speed_crud.NOT_CONFIRMED),
        neither: (CapState.not_applied, speed_crud.REMOVAL_PENDING),
    }

    await speed_push.push_entries(plans)

    assert nodes[was_personal].samples == [(20 * MBIT, 0, ())]
    assert nodes[rule_only].model.enforcing(email) == (20 * MBIT, 0, ())
    assert nodes[neither].model.enforcing(email) == UNCAPPED
    assert all((node.snapshots(), node.stale) == (0, []) for node in nodes.values())
    assert speed_push._state.heal_due == {}
    assert plan.for_node(was_personal) == SpeedEntry(email, 20 * MBIT, 0, revision)
    assert plan.for_node(rule_only) == SpeedEntry(email, 20 * MBIT, 0, revision)
    assert plan.for_node(neither) == SpeedEntry(email, 0, 0, revision)
    after = shown(await view(user_id), nodes)
    assert {node_id: (node.state, node.reason) for node_id, node in after.items()} == {
        was_personal: (CapState.applied, None),
        rule_only: (CapState.applied, None),
    }


async def test_a_clear_while_the_rule_is_asleep_clears_at_the_clears_revision_and_keeps_the_user_governed(seeds):
    (user_id,) = await seeds.users(1)
    email = str(user_id)
    (node_id,) = await seeds.nodes(1)
    rule_id = await seeds.rule(await seeds.level(20), active=False)
    await seed_members(rule_id, [user_id])
    node = WatchedNode(email)
    seeds.fleet.install({node_id: node})
    await speed_push.push_entries(await assign(user_id, await seeds.level(50)))
    assert node.model.enforcing(email) == (50 * MBIT, 0, ())

    plans = await assign(user_id, None)

    (plan,) = plans
    assert plan.for_node(node_id) == SpeedEntry(email, 0, 0, plan.revision)
    assert await group_cap(user_id) == plan.revision
    (waiting,) = shown(await view(user_id), [node_id]).values()
    assert (waiting.state, waiting.reason, waiting.effective) == (
        CapState.not_applied,
        speed_crud.REMOVAL_PENDING,
        None,
    )

    await speed_push.push_entries(plans)

    assert node.model.enforcing(email) == UNCAPPED
    seen = await view(user_id)
    assert seen.source == speed_crud.SOURCE_GROUP
    (done,) = shown(seen, [node_id]).values()
    assert (done.state, done.reason, done.effective) == (CapState.applied, None, None)


async def test_a_clear_for_a_user_without_member_rows_keeps_the_003_removal(seeds):
    (user_id,) = await seeds.users(1)
    email = str(user_id)
    (node_id,) = await seeds.nodes(1)
    node = WatchedNode(email)
    seeds.fleet.install({node_id: node})
    await speed_push.push_entries(await assign(user_id, await seeds.level(30)))

    plans = await assign(user_id, None)

    (plan,) = plans
    assert plan == PushPlan(speed_crud.clear_entry(user_id, plan.revision))
    assert await group_cap(user_id) is None
    row = (await statuses([node_id], user_id))[node_id]
    assert (row.state, row.reason, row.revision) == (CapState.not_applied, speed_crud.REMOVAL_PENDING, plan.revision)
    seen = await view(user_id)
    assert seen.source == speed_crud.SOURCE_NONE
    assert [(node.node_id, node.state, node.reason) for node in seen.per_node] == [
        (node_id, CapState.not_applied, speed_crud.REMOVAL_PENDING)
    ]

    await speed_push.push_entries(plans)

    assert node.model.enforcing(email) == UNCAPPED
    assert await statuses([node_id], user_id) == {}


async def test_a_push_sends_each_node_the_entry_its_plan_names_and_the_plans_fallback_elsewhere(seeds):
    planned, scoped = await seeds.users(2)
    named, other = await seeds.nodes(2)
    nodes = {named: SpeedNode(), other: SpeedNode()}
    seeds.fleet.install(nodes)
    plan = PushPlan(
        speed_crud.clear_entry(planned, 7),
        {named: speed_crud.cap_entry(planned, 7, 20, None, speed_crud.Scope(None, ("x",)))},
    )
    entry = speed_crud.cap_entry(scoped, 8, 10, 2, speed_crud.Scope(frozenset({other}), ()))

    await speed_push.push_entries([plan, entry])

    assert nodes[named].requests == [([(str(planned), 20 * MBIT, 0, 7), (str(scoped), 0, 0, 8)], False, 0)]
    assert nodes[named].tags == [{str(planned): ("x",), str(scoped): ()}]
    assert nodes[other].requests == [([(str(planned), 0, 0, 7), (str(scoped), 10 * MBIT, 2 * MBIT, 8)], False, 0)]


async def test_the_view_of_a_group_user_names_its_rules_and_the_merged_cap_on_each_node(seeds):
    (user_id,) = await seeds.users(1)
    tagged, plain, asleep_node = await seeds.nodes(3)
    narrow = await seeds.rule(await seeds.level(20), node_ids=[tagged], tags=["vmess"])
    wide = await seeds.rule(await seeds.level(50, 10))
    asleep = await seeds.rule(await seeds.level(5), node_ids=[asleep_node], active=False)
    await seed_members(narrow, [user_id])
    await seed_members(wide, [user_id])
    revision = await seed_members(asleep, [user_id])
    now = dt(2026, 12, 2, 12, 0, tzinfo=UTC)

    seen = await view(user_id, now)

    assert (seen.source, seen.level, seen.scope, seen.cap_revision) == (speed_crud.SOURCE_GROUP, None, None, revision)
    assert [
        (rule.id, rule.active_now, rule.active_applied, rule.next_change_at, rule.overridden) for rule in seen.rules
    ] == [
        (narrow, True, True, None, False),
        (wide, True, True, None, False),
        (asleep, True, False, None, False),
    ]
    nodes = shown(seen, [tagged, plain, asleep_node])
    assert set(nodes) == {tagged, plain, asleep_node}
    assert (nodes[tagged].effective, nodes[tagged].from_rules, nodes[tagged].warnings) == (
        speed_crud.EffectiveCap(20, 10, ()),
        (narrow, wide),
        ("stricter", "shared"),
    )
    assert (nodes[plain].effective, nodes[plain].from_rules, nodes[plain].warnings) == (
        speed_crud.EffectiveCap(50, 10, ()),
        (wide,),
        (),
    )
    assert (nodes[asleep_node].effective, nodes[asleep_node].from_rules) == (
        speed_crud.EffectiveCap(50, 10, ()),
        (wide,),
    )
    assert (nodes[tagged].state, nodes[tagged].reason) == (CapState.not_applied, speed_crud.NOT_CONFIRMED)


async def test_on_a_node_where_no_rule_is_active_the_view_reads_applied_only_once_the_node_holds_nothing(seeds):
    (user_id,) = await seeds.users(1)
    untouched, confirmed, behind, refused, unsupported = await seeds.nodes(5)
    rule_id = await seeds.rule(await seeds.level(20), active=False)
    revision = await seed_members(rule_id, [user_id])
    async with TestSession() as db:
        db.add_all(
            [
                PerNodeCapStatus(
                    node_id=confirmed,
                    user_id=user_id,
                    state=CapState.applied,
                    revision=revision,
                    confirmed_revision=revision,
                ),
                PerNodeCapStatus(
                    node_id=behind, user_id=user_id, state=CapState.not_applied, revision=revision, confirmed_revision=1
                ),
                PerNodeCapStatus(
                    node_id=refused,
                    user_id=user_id,
                    state=CapState.not_applied,
                    revision=revision,
                    confirmed_revision=1,
                    reason=speed_push.NODE_UNREACHABLE,
                ),
                PerNodeCapStatus(
                    node_id=unsupported,
                    user_id=user_id,
                    state=CapState.not_supported,
                    revision=revision,
                    reason=speed_push.NODE_UNSUPPORTED,
                ),
            ]
        )
        await db.commit()

    nodes = shown(await view(user_id), [untouched, confirmed, behind, refused, unsupported])

    assert {node_id: (node.state, node.reason, node.effective, node.from_rules) for node_id, node in nodes.items()} == {
        untouched: (CapState.applied, None, None, ()),
        confirmed: (CapState.applied, None, None, ()),
        behind: (CapState.not_applied, speed_crud.REMOVAL_PENDING, None, ()),
        refused: (CapState.not_applied, speed_push.NODE_UNREACHABLE, None, ()),
        unsupported: (CapState.not_supported, speed_push.NODE_UNSUPPORTED, None, ()),
    }


async def test_a_group_users_view_lists_an_unconfirmed_removal_on_a_node_no_rule_covers(seeds):
    (user_id,) = await seeds.users(1)
    covered, removing, settled = await seeds.nodes(3)
    rule_id = await seeds.rule(await seeds.level(20), node_ids=[covered])
    revision = await seed_members(rule_id, [user_id])
    async with TestSession() as db:
        db.add_all(
            [
                PerNodeCapStatus(
                    node_id=removing,
                    user_id=user_id,
                    state=CapState.not_applied,
                    revision=revision,
                    confirmed_revision=1,
                ),
                PerNodeCapStatus(
                    node_id=settled,
                    user_id=user_id,
                    state=CapState.applied,
                    revision=revision,
                    confirmed_revision=revision,
                ),
            ]
        )
        await db.commit()

    nodes = shown(await view(user_id), [covered, removing, settled])

    assert {node_id: (node.state, node.reason, node.effective) for node_id, node in nodes.items()} == {
        covered: (CapState.not_applied, speed_crud.NOT_CONFIRMED, speed_crud.EffectiveCap(20, None, ())),
        removing: (CapState.not_applied, speed_crud.REMOVAL_PENDING, None),
    }


async def test_the_view_of_a_personal_user_marks_every_rule_overridden_and_shows_the_personal_cap(seeds):
    (user_id,) = await seeds.users(1)
    chosen, skipped = await seeds.nodes(2)
    rule_id = await seeds.rule(await seeds.level(20))
    await seed_members(rule_id, [user_id])
    level = await seeds.level(50, 5)
    (plan,) = await assign(user_id, level, speed_crud.Scope(frozenset({chosen}), ("vmess",)))

    seen = await view(user_id)

    assert (seen.source, seen.level.id, seen.cap_revision) == (speed_crud.SOURCE_PERSONAL, level.id, plan.revision)
    assert seen.scope == speed_crud.Scope(frozenset({chosen}), ("vmess",))
    assert [(rule.id, rule.overridden) for rule in seen.rules] == [(rule_id, True)]
    nodes = shown(seen, [chosen, skipped])
    assert list(nodes) == [chosen]
    assert (nodes[chosen].effective, nodes[chosen].from_rules, nodes[chosen].warnings) == (
        speed_crud.EffectiveCap(50, 5, ("vmess",)),
        (),
        (),
    )


async def test_the_view_of_a_user_without_any_rule_or_level_is_unchanged_from_003(seeds):
    (user_id,) = await seeds.users(1)

    seen = await view(user_id)

    assert (seen.source, seen.level, seen.cap_revision, seen.per_node, seen.rules) == (
        speed_crud.SOURCE_NONE,
        None,
        None,
        [],
        [],
    )


async def test_the_view_reads_each_rules_schedule_at_the_given_instant_and_an_unloadable_zone_as_unknown(seeds):
    (user_id,) = await seeds.users(1)
    level = await seeds.level(20)
    window, broken, paused = (
        await seeds.rule(level, active=True),
        await seeds.rule(level, active=True),
        await seeds.rule(level, active=False, enabled=False),
    )
    await set_rule_flags(window, schedule_mode="window", window_start_minute=8 * 60, window_end_minute=60)
    await set_rule_flags(
        broken,
        schedule_mode="window",
        window_start_minute=8 * 60,
        window_end_minute=60,
        timezone="Mars/Olympus_Mons",
    )
    for rule_id in (window, broken, paused):
        await seed_members(rule_id, [user_id])

    afternoon = await view(user_id, dt(2026, 12, 2, 12, 0, tzinfo=UTC))
    night = await view(user_id, dt(2026, 12, 2, 22, 0, tzinfo=UTC))

    assert [(rule.id, rule.active_now, rule.active_applied, rule.next_change_at) for rule in afternoon.rules] == [
        (window, True, True, dt(2026, 12, 2, 21, 30, tzinfo=UTC)),
        (broken, None, True, None),
        (paused, False, False, None),
    ]
    assert [(rule.id, rule.active_now, rule.next_change_at) for rule in night.rules] == [
        (window, False, dt(2026, 12, 3, 4, 30, tzinfo=UTC)),
        (broken, None, None),
        (paused, False, None),
    ]
