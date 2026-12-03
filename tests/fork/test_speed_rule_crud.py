from dataclasses import replace
from datetime import UTC

import pytest
from sqlalchemy import func, select, update

from app.db.crud import bulk as bulk_crud
from app.db.models import Node
from app.fork.crud import speed as speed_crud, speed_rules as rules_crud
from app.fork.crud.speed_rules import AbsorbOutcome, RuleWarning
from app.fork.models.speed import CapState, PerNodeCapStatus, UserSpeedAssignment, user_speed_nodes
from app.fork.models.speed_rules import MAX_SPEED_RULES, SpeedRule, speed_rule_groups, speed_rule_nodes
from app.fork.operation import speed_push
from app.models.group import BulkGroup
from tests.api import TestSession
from tests.api.helpers import unique_name
from tests.fork.speed_helpers import (
    MBIT,
    RuleWorld,
    SpeedNode,
    absorb_into_rule,
    bump_counter,
    cap_status,
    create_rule_row,
    delete_rule_row,
    drop_groups,
    drop_rows,
    group_cap_revisions,
    join_group,
    local_instant,
    read_counter,
    read_marker,
    read_rule,
    rule_draft,
    rule_member_ids,
    update_rule_row,
)

NOW = local_instant(2026, 12, 2, 12, 0)
CANADA = "vmess-xhttp-canada"


@pytest.fixture
async def world(fleet):
    holder = RuleWorld(fleet)
    await bump_counter()
    yield holder
    await holder.close()


def _aware(value):
    return value if value is None or value.tzinfo else value.replace(tzinfo=UTC)


async def _personal(user_id: int, level, nodes=None, tags=()) -> None:
    async with TestSession() as db:
        await speed_crud.assign_level(
            db, user_id, level, speed_crud.Scope(frozenset(nodes) if nodes is not None else None, tuple(tags))
        )
        await db.commit()


async def _rule_rows(rule_id: int) -> tuple[set[int], set[int]]:
    async with TestSession() as db:
        groups = await db.execute(select(speed_rule_groups.c.group_id).where(speed_rule_groups.c.rule_id == rule_id))
        nodes = await db.execute(select(speed_rule_nodes.c.node_id).where(speed_rule_nodes.c.rule_id == rule_id))
        return set(groups.scalars()), set(nodes.scalars())


async def _snapshot_emails(node_id: int) -> dict[str, tuple[int, int, tuple[str, ...]]]:
    async with TestSession() as db:
        _revision, entries = await speed_crud.speed_snapshot(db, node_id)
    return {entry.email: (entry.down_bps, entry.up_bps, entry.inbound_tags) for entry in entries}


async def _views(**options) -> dict[int, rules_crud.RuleView]:
    async with TestSession() as db:
        views = await rules_crud.rule_views(db, **options)
    return {view.rule.id: view for view in views}


async def test_a_create_is_one_counter_step_that_materializes_members_caps_and_the_marker(world):
    first, second = await world.group(), await world.group()
    one, two = await world.users(2, first)
    (both,) = await world.users(1, first)
    await join_group(second, [both])
    (personal,) = await world.users(1, second)
    (outsider,) = await world.users(1)
    level = await world.level(20)
    await _personal(personal, await world.level(80))
    before = await read_counter()

    rule_id = await world.rule(rule_draft(level.id, [first, second]), NOW)

    revision = await read_counter()
    rule = await read_rule(rule_id)
    assert revision == before + 1 == rule.state_revision
    assert (rule.active, rule.enabled, rule.nodes_limited, rule.inbound_tags) == (True, True, False, None)
    assert _aware(rule.active_changed_at) == NOW
    assert await rule_member_ids(rule_id) == {one, two, both, personal}
    caps = await group_cap_revisions([one, two, both, personal, outsider])
    assert caps == {one: revision, two: revision, both: revision}
    assert await read_marker() == revision
    assert await _rule_rows(rule_id) == ({first, second}, set())


async def test_a_create_stores_the_scope_and_the_window_and_starts_inactive_outside_it(world):
    group = await world.group()
    await world.users(1, group)
    near, far = await world.nodes(2)
    level = await world.level(30, 5)
    early = local_instant(2026, 12, 2, 7, 59)
    opening = local_instant(2026, 12, 2, 8, 0)

    asleep = await world.rule(
        rule_draft(level.id, [group], nodes=[near, far], tags=["b-in", "a-in"], window=("08:00", "01:00")), early
    )
    awake = await world.rule(rule_draft(level.id, [group], window=("08:00", "01:00"), days=["mon", "wed"]), opening)
    paused = await world.rule(rule_draft(level.id, [group], enabled=False), opening)

    stored = await read_rule(asleep)
    assert (stored.active, stored.nodes_limited, stored.inbound_tags) == (False, True, ["a-in", "b-in"])
    schedule = (
        stored.schedule_mode,
        stored.window_start_minute,
        stored.window_end_minute,
        stored.days_mask,
        stored.timezone,
    )
    assert schedule == ("window", 480, 60, 127, "Asia/Tehran")
    assert await _rule_rows(asleep) == ({group}, {near, far})
    assert ((await read_rule(awake)).active, (await read_rule(awake)).days_mask) == (True, 5)
    assert ((await read_rule(paused)).active, (await read_rule(paused)).enabled) == (False, False)


async def test_a_taken_name_in_any_case_or_a_level_gone_is_refused_without_a_step(world):
    group = await world.group()
    level = await world.level(10)
    gone = await world.level(11)
    async with TestSession() as db:
        await db.delete(await speed_crud.get_level(db, gone.id))
        await db.commit()
    name = unique_name("Namah")
    await world.rule(rule_draft(level.id, [group], name=name), NOW)
    before = await read_counter()

    with pytest.raises(rules_crud.RuleNameTaken):
        await create_rule_row(rule_draft(level.id, [group], name=name.upper()), NOW)
    with pytest.raises(rules_crud.RuleLevelGone):
        await create_rule_row(rule_draft(gone.id, [group]), NOW)

    assert await read_counter() == before


async def test_the_rule_after_the_last_allowed_one_is_refused(world):
    group = await world.group()
    level = await world.level(10)
    async with TestSession() as db:
        existing = (await db.execute(select(func.count()).select_from(SpeedRule))).scalar_one()
    for _ in range(MAX_SPEED_RULES - existing):
        await world.rule(rule_draft(level.id, [group]), NOW)
    before = await read_counter()

    with pytest.raises(rules_crud.TooManyRules):
        await create_rule_row(rule_draft(level.id, [group]), NOW)

    assert await read_counter() == before


async def test_a_name_only_edit_makes_no_step_and_no_fan_out(world):
    group = await world.group()
    members = await world.users(3, group)
    level = await world.level(10)
    draft = rule_draft(level.id, [group], window=("08:00", "01:00"))
    rule_id = await world.rule(draft, NOW)
    created = await read_counter()
    marker = await read_marker()
    renamed = replace(draft, name=unique_name("renamed"))

    await update_rule_row(rule_id, renamed, local_instant(2026, 12, 2, 13, 0))

    stored = await read_rule(rule_id)
    assert stored.name == renamed.name
    assert stored.state_revision == created
    assert (await read_counter(), await read_marker()) == (created, marker)
    assert await group_cap_revisions(members) == {user_id: created for user_id in members}


async def test_an_edit_is_one_step_that_restamps_old_and_new_members_and_releases_leavers(world):
    old_group, new_group, other_group = await world.group(), await world.group(), await world.group()
    stays_elsewhere, leaves = await world.users(2, old_group)
    await join_group(other_group, [stays_elsewhere])
    (joins,) = await world.users(1, new_group)
    capped_node, unsupported_node = await world.nodes(2)
    level, faster = await world.level(20), await world.level(30)
    draft = rule_draft(level.id, [old_group])
    rule_id = await world.rule(draft, NOW)
    await world.rule(rule_draft(level.id, [other_group]), NOW)
    created = await read_counter()
    async with TestSession() as db:
        db.add_all(
            [
                PerNodeCapStatus(
                    node_id=capped_node,
                    user_id=leaves,
                    state=CapState.applied,
                    revision=created,
                    confirmed_revision=created,
                    attempts=3,
                ),
                PerNodeCapStatus(
                    node_id=unsupported_node, user_id=leaves, state=CapState.not_supported, revision=created
                ),
            ]
        )
        await db.commit()

    await update_rule_row(rule_id, replace(draft, level_id=faster.id, group_ids=(new_group,)), NOW)

    revision = await read_counter()
    stored = await read_rule(rule_id)
    assert revision == created + 1
    assert (stored.state_revision, stored.level_id) == (revision, faster.id)
    assert await _rule_rows(rule_id) == ({new_group}, set())
    assert await rule_member_ids(rule_id) == {joins}
    caps = await group_cap_revisions([stays_elsewhere, leaves, joins])
    assert caps == {stays_elsewhere: revision, joins: revision}
    rows = await cap_status([capped_node, unsupported_node], [leaves])
    owed = rows[(capped_node, leaves)]
    assert (owed.state, owed.revision, owed.reason, owed.attempts, owed.next_attempt_at) == (
        CapState.not_applied,
        revision,
        speed_crud.REMOVAL_PENDING,
        0,
        None,
    )
    assert (unsupported_node, leaves) not in rows
    assert await read_marker() == revision


async def test_pause_and_resume_are_edits_that_drop_and_restore_the_entries(world):
    group = await world.group()
    members = await world.users(2, group)
    (node,) = await world.nodes(1)
    level = await world.level(25)
    draft = rule_draft(level.id, [group])
    rule_id = await world.rule(draft, NOW)
    paused_at = local_instant(2026, 12, 2, 12, 5)
    resumed_at = local_instant(2026, 12, 2, 12, 10)

    await update_rule_row(rule_id, replace(draft, enabled=False), paused_at)

    paused = await read_rule(rule_id)
    pause_revision = await read_counter()
    assert (paused.active, paused.enabled, paused.state_revision) == (False, False, pause_revision)
    assert _aware(paused.active_changed_at) == paused_at
    assert await group_cap_revisions(members) == {user_id: pause_revision for user_id in members}
    assert await read_marker() == pause_revision
    assert not {str(user_id) for user_id in members} & set(await _snapshot_emails(node))

    await update_rule_row(rule_id, draft, resumed_at)

    resumed = await read_rule(rule_id)
    resume_revision = await read_counter()
    assert resume_revision == pause_revision + 1
    assert (resumed.active, resumed.enabled, _aware(resumed.active_changed_at)) == (True, True, resumed_at)
    listed = await _snapshot_emails(node)
    assert {str(user_id): listed[str(user_id)] for user_id in members} == {
        str(user_id): (25 * MBIT, 0, ()) for user_id in members
    }
    assert await read_marker() == resume_revision


async def test_a_delete_releases_its_members_and_leaves_no_row_of_the_rule(world):
    group, other = await world.group(), await world.group()
    kept, released = await world.users(2, group)
    await join_group(other, [kept])
    (node,) = await world.nodes(1)
    level = await world.level(40)
    rule_id = await world.rule(rule_draft(level.id, [group], nodes=[node], tags=[CANADA]), NOW)
    await world.rule(rule_draft(level.id, [other]), NOW)
    created = await read_counter()
    async with TestSession() as db:
        db.add(
            PerNodeCapStatus(
                node_id=node, user_id=released, state=CapState.applied, revision=created, confirmed_revision=created
            )
        )
        await db.commit()

    await delete_rule_row(rule_id)

    revision = await read_counter()
    assert revision == created + 1
    assert await read_rule(rule_id) is None
    assert await rule_member_ids(rule_id) == set()
    assert await _rule_rows(rule_id) == (set(), set())
    assert await group_cap_revisions([kept, released]) == {kept: revision}
    owed = (await cap_status([node], [released]))[(node, released)]
    assert (owed.state, owed.revision, owed.reason) == (CapState.not_applied, revision, speed_crud.REMOVAL_PENDING)
    assert await read_marker() == revision


async def test_every_write_refuses_a_rule_that_does_not_exist(world):
    group = await world.group()
    level = await world.level(10)
    async with TestSession() as db:
        missing = ((await db.execute(select(func.max(SpeedRule.id)))).scalar() or 0) + 1000
    before = await read_counter()

    with pytest.raises(rules_crud.RuleNotFound):
        await update_rule_row(missing, rule_draft(level.id, [group]), NOW)
    with pytest.raises(rules_crud.RuleNotFound):
        await delete_rule_row(missing)
    with pytest.raises(rules_crud.RuleNotFound):
        await absorb_into_rule(missing, dry_run=True, now=NOW)

    assert await read_counter() == before


async def _personal_rows(user_ids) -> dict[int, tuple[int, int]]:
    async with TestSession() as db:
        rows = await db.execute(
            select(UserSpeedAssignment.user_id, UserSpeedAssignment.level_id, UserSpeedAssignment.cap_revision).where(
                UserSpeedAssignment.user_id.in_(list(user_ids))
            )
        )
        return {user_id: (level_id, revision) for user_id, level_id, revision in rows.all()}


async def _personal_nodes(user_ids) -> set[int]:
    async with TestSession() as db:
        rows = await db.execute(
            select(user_speed_nodes.c.user_id).where(user_speed_nodes.c.user_id.in_(list(user_ids)))
        )
        return set(rows.scalars())


async def test_absorb_moves_exactly_the_matching_assignments_in_one_step_and_the_node_keeps_their_caps(world):
    group = await world.group()
    near, far = await world.nodes(2)
    nodes = {near: SpeedNode(), far: SpeedNode()}
    world.fleet.install(nodes)
    level, other_level = await world.level(20, 4), await world.level(35)
    exact = await world.users(3, group)
    wider, slower, retagged, plain = await world.users(4, group)
    for user_id in exact:
        await _personal(user_id, level, nodes=[near], tags=[CANADA])
    await _personal(wider, level, nodes=[near, far], tags=[CANADA])
    await _personal(slower, other_level, nodes=[near], tags=[CANADA])
    await _personal(retagged, level, nodes=[near], tags=["vless-reality"])
    rule_id = await world.rule(rule_draft(level.id, [group], nodes=[near], tags=[CANADA]), NOW)
    plain_revision = (await group_cap_revisions([plain]))[plain]
    await speed_push.run_speed_reconcile()
    before = {node_id: node.model.scoped() for node_id, node in nodes.items()}
    differing = await _personal_rows([wider, slower, retagged])
    counter = await read_counter()

    preview = await absorb_into_rule(rule_id, dry_run=True, now=NOW)

    assert preview == AbsorbOutcome(
        matching=3, differing=3, rule_active_now=True, uncapped_until_window_opens=False, moved=0
    )
    assert await read_counter() == counter

    moved = await absorb_into_rule(rule_id, dry_run=False, now=NOW)

    revision = await read_counter()
    assert moved == replace(preview, moved=3)
    assert revision == counter + 1
    assert await _personal_rows(exact) == {}
    assert await _personal_nodes(exact) == set()
    assert await _personal_rows([wider, slower, retagged]) == differing
    assert await group_cap_revisions([*exact, plain]) == {
        **{user_id: revision for user_id in exact},
        plain: plain_revision,
    }
    assert await read_marker() == revision
    for node in nodes.values():
        node.requests.clear()

    await speed_push.run_speed_reconcile()

    for node_id, node in nodes.items():
        assert [replace_all for _entries, replace_all, _snapshot in node.requests] == [True]
        after = node.model.scoped()
        for user_id in exact:
            assert after.get(str(user_id)) == before[node_id].get(str(user_id))
    assert nodes[near].model.scoped()[str(exact[0])] == (20 * MBIT, 4 * MBIT, (CANADA,))
    assert str(exact[0]) not in nodes[far].model.scoped()


async def test_absorb_warns_that_moved_users_wait_uncapped_while_the_window_is_closed(world):
    group = await world.group()
    (user_id,) = await world.users(1, group)
    level = await world.level(10)
    await _personal(user_id, level)
    rule_id = await world.rule(rule_draft(level.id, [group], window=("08:00", "09:00")), NOW)
    counter = await read_counter()

    preview = await absorb_into_rule(rule_id, dry_run=True, now=NOW)

    assert preview == AbsorbOutcome(
        matching=1, differing=0, rule_active_now=False, uncapped_until_window_opens=True, moved=0
    )
    assert await read_counter() == counter


async def test_views_count_members_and_overrides_and_report_each_warning(world):
    counted_group, empty_group, doomed_group, serverless_group, paused_group, zoned_group = [
        await world.group() for _ in range(6)
    ]
    members = await world.users(3, counted_group)
    await _personal(members[0], await world.level(90))
    await world.users(1, doomed_group)
    await world.users(1, serverless_group)
    await world.users(1, paused_group)
    await world.users(1, zoned_group)
    (doomed_node,) = await world.nodes(1)
    level = await world.level(15)
    counted = await world.rule(rule_draft(level.id, [counted_group], tags=["known", "ghost"]), NOW)
    hollow = await world.rule(rule_draft(level.id, [empty_group]), NOW)
    orphan = await world.rule(rule_draft(level.id, [doomed_group]), NOW)
    serverless = await world.rule(rule_draft(level.id, [serverless_group], nodes=[doomed_node]), NOW)
    paused = await world.rule(rule_draft(level.id, [paused_group], enabled=False), NOW)
    zoned = await world.rule(rule_draft(level.id, [zoned_group], window=("08:00", "01:00")), NOW)
    await drop_groups([doomed_group])
    world.group_ids.remove(doomed_group)
    await drop_rows(Node, [doomed_node])
    async with TestSession() as db:
        await db.execute(update(SpeedRule).where(SpeedRule.id == zoned).values(timezone="Mars/Olympus"))
        await db.commit()
    await rules_crud.refresh(NOW)
    ruled = [counted, hollow, orphan, serverless, paused, zoned]

    views = await _views(now=NOW, inbounds=["known"], rule_ids=ruled)

    assert list(views) == ruled
    view = views[counted]
    assert (view.members, view.overridden_by_personal) == (3, 1)
    assert (view.group_ids, view.node_ids, view.active_now, view.next_change_at, view.zone_error) == (
        (counted_group,),
        None,
        True,
        None,
        None,
    )
    assert set(view.group_names) == {counted_group}
    assert view.level.id == level.id
    assert view.warnings == (RuleWarning(rules_crud.UNKNOWN_TAGS, tags=("ghost",)),)
    assert views[hollow].warnings == (RuleWarning(rules_crud.NO_MEMBERS),)
    assert (views[orphan].group_ids, views[orphan].members) == ((), 0)
    assert views[orphan].warnings == (RuleWarning(rules_crud.NO_GROUPS), RuleWarning(rules_crud.NO_MEMBERS))
    assert views[serverless].node_ids == ()
    assert views[serverless].warnings == (RuleWarning(rules_crud.NO_SERVERS),)
    assert (views[paused].active_now, views[paused].warnings) == (False, (RuleWarning(rules_crud.PAUSED),))
    zoned_view = views[zoned]
    assert (zoned_view.active_now, zoned_view.next_change_at) == (None, None)
    assert "Mars/Olympus" in zoned_view.zone_error
    assert zoned_view.warnings == (RuleWarning(rules_crud.ZONE_ERROR),)

    allowed = await _views(now=NOW, inbounds=["known"], allowed_group_ids={counted_group, empty_group})
    assert [rule_id for rule_id in allowed if rule_id in ruled] == [counted, hollow]


async def test_a_window_view_reports_the_next_change_and_its_state_at_the_given_instant(world):
    group = await world.group()
    await world.users(1, group)
    level = await world.level(15)
    rule_id = await world.rule(rule_draft(level.id, [group], window=("08:00", "01:00")), NOW)

    views = await _views(now=NOW, inbounds=[], rule_ids=[rule_id])

    view = views[rule_id]
    assert (view.active_now, view.next_change_at) == (True, local_instant(2026, 12, 3, 1, 0))
    late = await _views(now=local_instant(2026, 12, 3, 2, 0), inbounds=[], rule_ids=[rule_id])
    assert (late[rule_id].active_now, late[rule_id].next_change_at) == (False, local_instant(2026, 12, 3, 8, 0))


async def test_overlaps_name_the_other_rule_and_the_nodes_they_share(world):
    shared_group, tag_group, lone_group, hidden_group = [await world.group() for _ in range(4)]
    await world.users(1, shared_group)
    await world.users(1, tag_group)
    await world.users(1, lone_group)
    one, two, three = await world.nodes(3)
    fast, slow = await world.level(50), await world.level(20)
    wide = await world.rule(rule_draft(fast.id, [shared_group], nodes=[one, two]), NOW)
    narrow = await world.rule(rule_draft(slow.id, [shared_group], nodes=[two, three]), NOW)
    twin = await world.rule(rule_draft(fast.id, [shared_group], nodes=[one]), NOW)
    tagged = await world.rule(rule_draft(fast.id, [tag_group], tags=["a-in"]), NOW)
    untagged = await world.rule(rule_draft(fast.id, [tag_group]), NOW)
    lone = await world.rule(rule_draft(slow.id, [lone_group]), NOW)
    hidden = await world.rule(rule_draft(slow.id, [shared_group, hidden_group], nodes=[one]), NOW)
    ruled = [wide, narrow, twin, tagged, untagged, lone, hidden]

    views = await _views(now=NOW, inbounds=["a-in"], rule_ids=ruled)

    def overlap(rule_id, node_ids):
        return RuleWarning(rules_crud.OVERLAPS, rule_id=rule_id, node_ids=node_ids)

    assert views[wide].warnings == (overlap(narrow, (two,)), overlap(hidden, (one,)))
    assert views[narrow].warnings == (overlap(wide, (two,)),)
    assert views[twin].warnings == (overlap(hidden, (one,)),)
    assert views[tagged].warnings == (overlap(untagged, None),)
    assert views[untagged].warnings == (overlap(tagged, None),)
    assert views[lone].warnings == ()
    assert views[hidden].warnings == (overlap(wide, (one,)), overlap(twin, (one,)))

    limited = await _views(now=NOW, inbounds=["a-in"], allowed_group_ids={shared_group}, rule_ids=ruled)
    assert list(limited) == [wide, narrow, twin]
    assert limited[wide].warnings == (overlap(narrow, (two,)), overlap(None, (one,)))
    assert limited[twin].warnings == (overlap(None, (one,)),)


async def test_absorb_never_moves_a_member_who_left_the_rule_groups_before_the_refresh(world):
    group = await world.group()
    (node_id,) = await world.nodes(1)
    node = SpeedNode()
    world.fleet.install({node_id: node})
    level = await world.level(20)
    stays, leaver = await world.users(2, group)
    for user_id in (stays, leaver):
        await _personal(user_id, level)
    rule_id = await world.rule(rule_draft(level.id, [group]), NOW)
    await speed_push.run_speed_reconcile()
    capped = {str(stays): (20 * MBIT, 0), str(leaver): (20 * MBIT, 0)}
    assert {email: node.model.enforced().get(email) for email in capped} == capped
    async with TestSession() as db:
        await bulk_crud.remove_groups_from_users(db, BulkGroup(group_ids={group}, users={leaver}))
        await db.commit()
    counter = await read_counter()

    preview = await absorb_into_rule(rule_id, dry_run=True, now=NOW)

    assert (preview.matching, preview.differing, preview.moved) == (1, 0, 0)
    assert await read_counter() == counter
    assert await rule_member_ids(rule_id) == {stays, leaver}

    moved = await absorb_into_rule(rule_id, dry_run=False, now=NOW)

    revision = await read_counter()
    assert (moved.matching, moved.moved) == (1, 1)
    assert revision == counter + 1
    assert await rule_member_ids(rule_id) == {stays}
    assert set(await _personal_rows([stays, leaver])) == {leaver}
    assert await group_cap_revisions([stays, leaver]) == {stays: revision}
    assert (await rules_crud.refresh(NOW)).revision is None

    await speed_push.run_speed_reconcile()

    assert {email: node.model.enforced().get(email) for email in capped} == capped
