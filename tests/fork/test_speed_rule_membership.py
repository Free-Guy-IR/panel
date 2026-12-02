from types import SimpleNamespace

import pytest
from sqlalchemy import delete, insert, select

from app.db.crud import bulk as bulk_crud, group as group_crud, user as user_crud
from app.db.models import Group, NextPlan, UserTemplate, template_group_association
from app.fork.crud import speed as speed_crud, speed_rules as rules_crud
from app.fork.models.speed_rules import speed_rule_groups
from app.fork.operation import speed_push
from app.models.group import BulkGroup
from app.models.user import UserCreate, UserModify
from tests.api import TestSession
from tests.api.helpers import unique_name
from tests.fork.speed_helpers import (
    MBIT,
    RuleWorld,
    SpeedNode,
    bump_counter,
    group_cap_revisions,
    local_instant,
    read_counter,
    read_marker,
    rule_draft,
    rule_member_ids,
)

NOW = local_instant(2026, 12, 2, 12, 0)


@pytest.fixture
async def ruled(fleet):
    world = RuleWorld(fleet)
    await bump_counter()
    group, other = await world.group(), await world.group()
    (node_id,) = await world.nodes(1)
    node = SpeedNode()
    fleet.install({node_id: node})
    level = await world.level(20)
    rule_id = await world.rule(rule_draft(level.id, [group]), NOW)
    await speed_push.run_speed_reconcile()
    node.requests.clear()
    holder = SimpleNamespace(
        world=world, group=group, other=other, node_id=node_id, node=node, rule_id=rule_id, templates=[]
    )
    yield holder
    if holder.templates:
        async with TestSession() as db:
            await db.execute(
                delete(template_group_association).where(
                    template_group_association.c.user_template_id.in_(holder.templates)
                )
            )
            await db.execute(delete(UserTemplate).where(UserTemplate.id.in_(holder.templates)))
            await db.commit()
    await world.close()


async def _groups(db, *group_ids) -> list[Group]:
    return list((await db.execute(select(Group).where(Group.id.in_(group_ids)))).scalars())


def _track(ruled, user_ids) -> list[int]:
    ruled.world.fleet.user_ids.extend(user_ids)
    return list(user_ids)


async def _by_create_user(ruled) -> list[int]:
    async with TestSession() as db:
        user = await user_crud.create_user(
            db,
            UserCreate(username=unique_name("joiner"), group_ids=[ruled.group]),
            await _groups(db, ruled.group),
            None,
        )
        return _track(ruled, [user.id])


async def _by_create_users_bulk(ruled) -> list[int]:
    async with TestSession() as db:
        users = await user_crud.create_users_bulk(
            db,
            [UserCreate(username=unique_name("bulkjoin"), group_ids=[ruled.group]) for _ in range(3)],
            await _groups(db, ruled.group),
            None,
        )
        return _track(ruled, [user.id for user in users])


async def _by_modify_user(ruled) -> list[int]:
    (user_id,) = await ruled.world.users(1, ruled.other)
    async with TestSession() as db:
        db_user = await user_crud.get_user_by_id(db, user_id)
        await user_crud.modify_user(db, db_user, UserModify(group_ids=[ruled.group, ruled.other]))
    return [user_id]


async def _by_next_plan(ruled) -> list[int]:
    (user_id,) = await ruled.world.users(1, ruled.other)
    async with TestSession() as db:
        template = UserTemplate(
            name=unique_name("plan"),
            username_prefix=None,
            username_suffix=None,
            extra_settings=None,
            groups=await _groups(db, ruled.group),
            data_limit=0,
            expire_duration=0,
        )
        db.add(template)
        await db.flush()
        ruled.templates.append(template.id)
        db.add(NextPlan(user_id=user_id, user_template_id=template.id))
        await db.commit()
    async with TestSession() as db:
        await user_crud.reset_user_by_next(db, await user_crud.get_user_by_id(db, user_id))
    return [user_id]


async def _by_bulk_add(ruled) -> list[int]:
    user_ids = await ruled.world.users(2, ruled.other)
    async with TestSession() as db:
        await bulk_crud.add_groups_to_users(db, BulkGroup(group_ids={ruled.group}, users=set(user_ids)))
        await db.commit()
    return user_ids


JOINS = [_by_create_user, _by_create_users_bulk, _by_modify_user, _by_next_plan, _by_bulk_add]


@pytest.mark.parametrize(
    "join", JOINS, ids=["create_user", "create_users_bulk", "modify_user", "reset_user_by_next", "add_groups"]
)
async def test_a_member_added_by_any_upstream_writer_is_capped_by_one_refresh_in_the_same_round(ruled, join):
    joined = await join(ruled)
    before = await read_counter()

    summary = await rules_crud.refresh(NOW)
    await speed_push.run_speed_reconcile()

    revision = await read_counter()
    assert revision == before + 1 == summary.revision
    assert (summary.pairs_added, summary.pairs_removed, summary.users_restamped, summary.users_released) == (
        len(joined),
        0,
        len(joined),
        0,
    )
    assert (summary.toggled_rule_ids, summary.fanned_out) == ((), False)
    assert set(joined) <= await rule_member_ids(ruled.rule_id)
    assert await group_cap_revisions(joined) == {user_id: revision for user_id in joined}
    enforced = ruled.node.model.enforced()
    assert {user_id: enforced.get(str(user_id)) for user_id in joined} == {
        user_id: (20 * MBIT, 0) for user_id in joined
    }
    assert [replace_all for _entries, replace_all, _snapshot in ruled.node.requests] == [False]

    quiet = await rules_crud.refresh(NOW)

    assert quiet.revision is None
    assert await read_counter() == revision


async def _by_modify_away(ruled, user_ids) -> None:
    for user_id in user_ids:
        async with TestSession() as db:
            db_user = await user_crud.get_user_by_id(db, user_id)
            await user_crud.modify_user(db, db_user, UserModify(group_ids=[ruled.other]))


async def _by_bulk_remove(ruled, user_ids) -> None:
    async with TestSession() as db:
        await bulk_crud.remove_groups_from_users(db, BulkGroup(group_ids={ruled.group}, users=set(user_ids)))
        await db.commit()


async def _by_group_delete(ruled, user_ids) -> None:
    async with TestSession() as db:
        await group_crud.remove_groups(db, [ruled.group])
    ruled.world.group_ids.remove(ruled.group)


LEAVES = [_by_modify_away, _by_bulk_remove, _by_group_delete]


@pytest.mark.parametrize("leave", LEAVES, ids=["modify_user", "remove_groups_from_users", "remove_groups"])
async def test_a_member_removed_by_any_upstream_writer_is_released_by_one_refresh_in_the_same_round(ruled, leave):
    leavers = await ruled.world.users(2, ruled.group)
    await rules_crud.refresh(NOW)
    await speed_push.run_speed_reconcile()
    assert all(str(user_id) in ruled.node.model.enforced() for user_id in leavers)
    ruled.node.requests.clear()
    before = await read_counter()

    await leave(ruled, leavers)
    summary = await rules_crud.refresh(NOW)
    await speed_push.run_speed_reconcile()

    revision = await read_counter()
    assert revision == before + 1 == summary.revision
    assert (summary.pairs_added, summary.pairs_removed, summary.users_restamped, summary.users_released) == (
        0,
        2,
        0,
        2,
    )
    assert not set(leavers) & await rule_member_ids(ruled.rule_id)
    assert await group_cap_revisions(leavers) == {}
    enforced = ruled.node.model.enforced()
    assert not any(str(user_id) in enforced for user_id in leavers)
    assert [replace_all for _entries, replace_all, _snapshot in ruled.node.requests] == [False]


@pytest.mark.parametrize("many", [False, True], ids=["remove_user", "remove_users"])
async def test_a_deleted_member_needs_no_step_and_the_next_snapshot_drops_it(ruled, many):
    doomed = await ruled.world.users(2, ruled.group)
    await rules_crud.refresh(NOW)
    await speed_push.run_speed_reconcile()
    assert all(str(user_id) in ruled.node.model.enforced() for user_id in doomed)
    before = await read_counter()

    async with TestSession() as db:
        users = [await user_crud.get_user_by_id(db, user_id) for user_id in doomed]
        if many:
            await user_crud.remove_users(db, users)
        else:
            for user in users:
                await user_crud.remove_user(db, user)
    summary = await rules_crud.refresh(NOW)

    assert summary.revision is None
    assert await read_counter() == before
    assert not set(doomed) & await rule_member_ids(ruled.rule_id)
    assert await group_cap_revisions(doomed) == {}

    ruled.node.requests.clear()
    speed_push.request_speed_reconcile(ruled.node_id)
    await speed_push.run_speed_reconcile()

    entries, replace_all, _snapshot = ruled.node.requests[-1]
    assert replace_all is True
    assert not {str(user_id) for user_id in doomed} & {entry[0] for entry in entries}
    assert not any(str(user_id) in ruled.node.model.enforced() for user_id in doomed)


async def test_a_member_with_a_personal_level_gets_a_member_row_and_keeps_its_personal_cap(ruled):
    (user_id,) = await ruled.world.users(1)
    personal = await ruled.world.level(70)
    async with TestSession() as db:
        await speed_crud.assign_level(db, user_id, personal)
        await db.commit()
    await speed_push.run_speed_reconcile()
    async with TestSession() as db:
        await bulk_crud.add_groups_to_users(db, BulkGroup(group_ids={ruled.group}, users={user_id}))
        await db.commit()

    summary = await rules_crud.refresh(NOW)
    await speed_push.run_speed_reconcile()

    assert (summary.pairs_added, summary.users_restamped) == (1, 0)
    assert user_id in await rule_member_ids(ruled.rule_id)
    assert await group_cap_revisions([user_id]) == {}
    assert ruled.node.model.enforced()[str(user_id)] == (70 * MBIT, 0)


async def test_a_user_in_two_groups_of_one_rule_is_one_member(ruled):
    async with TestSession() as db:
        await db.execute(insert(speed_rule_groups), [{"rule_id": ruled.rule_id, "group_id": ruled.other}])
        await db.commit()
    (user_id,) = await ruled.world.users(1, ruled.group)
    async with TestSession() as db:
        await bulk_crud.add_groups_to_users(db, BulkGroup(group_ids={ruled.other}, users={user_id}))
        await db.commit()

    summary = await rules_crud.refresh(NOW)

    assert (summary.pairs_added, summary.users_restamped) == (1, 1)
    assert user_id in await rule_member_ids(ruled.rule_id)


async def test_more_than_a_thousand_changed_users_raise_the_marker_and_a_thousand_do_not(ruled):
    await ruled.world.users(rules_crud.FANOUT_USERS, ruled.group)
    marker = await read_marker()

    fewer = await rules_crud.refresh(NOW)

    assert (fewer.users_restamped, fewer.fanned_out) == (rules_crud.FANOUT_USERS, False)
    assert await read_marker() == marker

    await ruled.world.users(rules_crud.FANOUT_USERS + 1, ruled.group)

    more = await rules_crud.refresh(NOW)

    assert (more.users_restamped, more.fanned_out) == (rules_crud.FANOUT_USERS + 1, True)
    assert await read_marker() == more.revision
