from app.fork.models.speed import CapState, PerNodeCapStatus
from app.fork.operation import speed_push
from tests.api import TestSession
from tests.fork.speed_helpers import NodeModel, SpeedNode, seed_members
from tests.fork.test_speed_rule_levels_crud import counter
from tests.fork.test_speed_rule_source_switch import MBIT, UNCAPPED, seeds, statuses

__all__ = ["seeds"]


def kinds(node: SpeedNode) -> list[bool]:
    return [replace_all for _, replace_all, _ in node.requests]


async def test_a_node_ahead_of_the_counter_is_healed_and_the_group_entries_land(seeds):
    (user_id,) = await seeds.users(1)
    email = str(user_id)
    (node_id,) = await seeds.nodes(1)
    rule_id = await seeds.rule(await seeds.level(20, 4), tags=["vless-reality"])
    await seed_members(rule_id, [user_id])
    floor = await counter() + 1_000_000_000
    node = SpeedNode(model=NodeModel(floor=floor))
    seeds.fleet.install({node_id: node})
    speed_push._state.mark_reconciled(node_id, True, floor)

    await speed_push.run_speed_reconcile()

    assert kinds(node) == [False, True]
    assert node.requests[1][2] > floor
    assert node.model.scoped()[email] == (20 * MBIT, 4 * MBIT, ("vless-reality",))
    row = (await statuses([node_id], user_id))[node_id]
    assert (row.state, row.confirmed_revision > floor) == (CapState.applied, True)
    assert await counter() > floor


async def test_an_equal_revision_holding_other_caps_for_a_group_user_is_stale_and_healed(seeds):
    (user_id,) = await seeds.users(1)
    email = str(user_id)
    (node_id,) = await seeds.nodes(1)
    rule_id = await seeds.rule(await seeds.level(20))
    revision = await seed_members(rule_id, [user_id])
    node = SpeedNode()
    node.model.caps[email] = (50 * MBIT, 0, revision, ())
    seeds.fleet.install({node_id: node})
    speed_push._state.mark_reconciled(node_id, True, revision)

    await speed_push.run_speed_reconcile()

    assert kinds(node) == [False, True]
    assert node.requests[0][0] == [(email, 20 * MBIT, 0, revision)]
    healing_revision = node.requests[1][2]
    assert healing_revision > revision
    assert node.model.scoped()[email] == (20 * MBIT, 0, ())
    row = (await statuses([node_id], user_id))[node_id]
    assert (row.state, row.confirmed_revision) == (CapState.applied, healing_revision)


async def test_a_colliding_clear_for_a_group_user_no_rule_covers_on_that_node_is_healed_off_the_node(seeds):
    (user_id,) = await seeds.users(1)
    email = str(user_id)
    covered, uncovered = await seeds.nodes(2)
    rule_id = await seeds.rule(await seeds.level(20), node_ids=[covered])
    revision = await seed_members(rule_id, [user_id])
    async with TestSession() as db:
        db.add(
            PerNodeCapStatus(
                node_id=uncovered, user_id=user_id, state=CapState.not_applied, revision=revision, confirmed_revision=1
            )
        )
        await db.commit()
    node = SpeedNode()
    node.model.caps[email] = (20 * MBIT, 0, revision, ())
    seeds.fleet.install({uncovered: node})
    speed_push._state.mark_reconciled(uncovered, True, revision)

    await speed_push.run_speed_reconcile()

    assert kinds(node) == [False, True]
    assert node.requests[0][0] == [(email, 0, 0, revision)]
    assert node.model.enforcing(email) == UNCAPPED
    row = (await statuses([uncovered], user_id))[uncovered]
    assert (row.state, row.confirmed_revision) == (CapState.applied, node.requests[1][2])
