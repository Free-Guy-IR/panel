import os
import random
from collections import defaultdict
from dataclasses import replace

import pytest
from PasarGuardNodeBridge import NodeAPIError
from sqlalchemy import select

from app.db.base import begin_immediate_if_sqlite
from app.db.crud import bulk as bulk_crud, user as user_crud
from app.db.models import Group
from app.fork.crud import speed as speed_crud, speed_rules as rules_crud
from app.fork.crud.speed_rules import RuleDraft
from app.fork.models.speed import CapState, UserSpeedAssignment, user_speed_nodes
from app.fork.models.speed_rules import SpeedRule, SpeedRuleMember, UserSpeedGroupCap, speed_rule_nodes
from app.fork.operation import speed_push
from app.fork.operation.node_connect_generation import bump_connect_generation
from app.fork.speed_schedule import ALWAYS, EVERY_DAY, WINDOW, next_change
from app.models.group import BulkGroup
from app.models.user import UserCreate, UserModify
from tests.api.helpers import unique_name
from tests.fork.speed_helpers import RuleWorld, SpeedNode, bump_counter, join_group, local_instant
from tests.fork.test_speed_rule_interleaving import (
    UNCAPPED,
    Truth,
    consistent_reads,
    expected_caps,
    invariant_failures,
    read_derived,
    read_truth,
    wire,
)

FULL = os.environ.get("SPEED_RULES_MODEL") == "full"
SEED_COUNT = 300 if FULL else 6
STEP_COUNT = int(os.environ.get("SPEED_RULES_MODEL_STEPS", "300" if FULL else "80"))
START = local_instant(2026, 12, 2, 6, 0)
TAGS = ("t1", "t2")
ZONES = ("Asia/Tehran", "UTC", "Asia/Tokyo")
MAX_RULES = 4
MAX_USERS = 14
MIN_USERS = 4
CHECK_EVERY = 40
QUIET_TICKS = (11.0,) * 5 + (120.0,) * 30
JUMPS = (60, 300, 1800, 3600, 4 * 3600, 9 * 3600, 26 * 3600)
DOWN_CHOICES = (10, 20, 30, 40, 50, 80)
UP_CHOICES = (None, 5, 8, 10)
FAULTS = ("lose", "silent", "fail", "duplicate", "replay")
OPERATIONS = (
    ("round", 22),
    ("create_rule", 6),
    ("edit_rule", 6),
    ("pause_rule", 3),
    ("delete_rule", 2),
    ("add_groups", 6),
    ("remove_groups", 5),
    ("modify_user", 5),
    ("create_user", 3),
    ("remove_user", 1),
    ("assign", 6),
    ("assign_matching", 4),
    ("clear", 5),
    ("level_edit", 4),
    ("absorb", 3),
    ("jump", 8),
    ("fault", 6),
    ("reconnect", 2),
    ("push_deferred", 3),
)


def _seeds() -> list[int]:
    chosen = os.environ.get("SPEED_RULES_MODEL_SEEDS")
    if not chosen:
        return list(range(SEED_COUNT))
    first, _, last = chosen.partition("-")
    return list(range(int(first), int(last)))


class FaultyNode(SpeedNode):
    def __init__(self):
        super().__init__()
        self.fail_next = 0
        self.duplicate_next = 0
        self.seen: list = []

    async def set_user_speeds(self, request, timeout=None):
        if self.fail_next:
            self.fail_next -= 1
            raise NodeAPIError(503, "core is not started yet")
        if self.duplicate_next:
            self.duplicate_next -= 1
            self.apply(request)
        self.seen = [*self.seen[-19:], request]
        return await super().set_user_speeds(request, timeout)

    def apply(self, request) -> None:
        entries = [
            (entry.email, entry.down_bps, entry.up_bps, entry.revision, tuple(getattr(entry, "inbound_tags", ())))
            for entry in request.entries
        ]
        if request.replace_all:
            self.model.replace_all(entries, request.snapshot_revision)
        else:
            self.model.diff(entries)

    def calm(self) -> None:
        self.fail_next = 0
        self.duplicate_next = 0
        self.lose_responses = 0
        self.answer_nothing = 0


async def read_coverage(db, user_ids, rule_ids, node_ids) -> dict[int, set[str]]:
    users = sorted(user_ids)
    rules = sorted(rule_ids)
    personal = dict(
        (
            await db.execute(
                select(UserSpeedAssignment.user_id, UserSpeedAssignment.nodes_limited).where(
                    UserSpeedAssignment.user_id.in_(users)
                )
            )
        ).all()
    )
    chosen: dict[int, set[int]] = defaultdict(set)
    for user_id, node_id in (
        await db.execute(
            select(user_speed_nodes.c.user_id, user_speed_nodes.c.node_id).where(user_speed_nodes.c.user_id.in_(users))
        )
    ).all():
        chosen[user_id].add(node_id)
    capped = set(
        (await db.execute(select(UserSpeedGroupCap.user_id).where(UserSpeedGroupCap.user_id.in_(users)))).scalars()
    )
    member_rules: dict[int, set[int]] = defaultdict(set)
    for user_id, rule_id in (
        await db.execute(
            select(SpeedRuleMember.user_id, SpeedRuleMember.rule_id).where(SpeedRuleMember.user_id.in_(users))
        )
    ).all():
        member_rules[user_id].add(rule_id)
    live = {
        rule_id: bool(limited)
        for rule_id, enabled, active, limited in (
            await db.execute(
                select(SpeedRule.id, SpeedRule.enabled, SpeedRule.active, SpeedRule.nodes_limited).where(
                    SpeedRule.id.in_(rules)
                )
            )
        ).all()
        if enabled and active
    }
    rule_nodes: dict[int, set[int]] = defaultdict(set)
    for rule_id, node_id in (
        await db.execute(
            select(speed_rule_nodes.c.rule_id, speed_rule_nodes.c.node_id).where(speed_rule_nodes.c.rule_id.in_(rules))
        )
    ).all():
        rule_nodes[rule_id].add(node_id)
    covered: dict[int, set[str]] = {node_id: set() for node_id in node_ids}
    for user_id in users:
        for node_id in node_ids:
            if user_id in personal:
                held = not personal[user_id] or node_id in chosen[user_id]
            else:
                held = user_id in capped and any(
                    rule_id in live and (not live[rule_id] or node_id in rule_nodes[rule_id])
                    for rule_id in member_rules[user_id]
                )
            if held:
                covered[node_id].add(str(user_id))
    return covered


def _scope_text(scope: speed_crud.Scope) -> str:
    nodes = "every node" if scope.nodes is None else f"nodes {sorted(scope.nodes)}"
    return f"{nodes}, tags {list(scope.inbound_tags) or 'all'}"


def _draft_text(draft: RuleDraft) -> str:
    schedule = "always"
    if draft.schedule_mode == WINDOW:
        schedule = (
            f"window {draft.window_start_minute}-{draft.window_end_minute} days {draft.days_mask} {draft.timezone}"
        )
    return (
        f"level {draft.level_id}, groups {list(draft.group_ids)}, {_scope_text(draft.scope)}, {schedule}, "
        f"enabled {draft.enabled}"
    )


class Model:
    def __init__(self, world: RuleWorld, seed: int):
        self.world = world
        self.fleet = world.fleet
        self.seed = seed
        self.rng = random.Random(seed)
        self.step = 0
        self.log: list[str] = []
        self.drafts: dict[int, RuleDraft] = {}
        self.deferred: list = []
        self.removed: set[int] = set()
        self.user_ids: list[int] = []
        self.group_ids: list[int] = []
        self.level_ids: list[int] = []
        self.node_ids: list[int] = []
        self.nodes: dict[int, FaultyNode] = {}
        self.previous: tuple[dict, dict] | None = None
        self.violations: list[str] = []
        self.delivered = False

    def session(self):
        return speed_push.GetDB.sessions()

    def alive(self) -> list[int]:
        return [user_id for user_id in self.user_ids if user_id not in self.removed]

    def pick(self, population, low: int, high: int) -> list:
        listed = list(population)
        return self.rng.sample(listed, min(len(listed), self.rng.randint(low, high)))

    def fail(self, problems) -> None:
        recent = "\n".join(self.log[-30:])
        raise AssertionError(f"seed {self.seed} failed at step {self.step}: {problems}\nlast steps:\n{recent}")

    async def truth(self) -> Truth:
        async with self.session() as db:
            await consistent_reads(db)
            return await read_truth(db, self.user_ids, self.world.rule_ids, self.level_ids)

    async def derived(self):
        async with self.session() as db:
            await consistent_reads(db)
            return await read_derived(db, self.user_ids, self.world.rule_ids)

    async def views(self) -> dict:
        async with self.session() as db:
            await consistent_reads(db)
            return {
                user_id: await speed_crud.user_cap_view(db, user_id, {}, self.fleet.clock) for user_id in self.alive()
            }

    async def build(self) -> None:
        self.fleet.clock = START
        await bump_counter()
        self.group_ids = [await self.world.group() for _ in range(3)]
        self.node_ids = await self.world.nodes(3)
        self.nodes = {node_id: FaultyNode() for node_id in self.node_ids}
        self.fleet.install(self.nodes)
        self.level_ids = [(await self.world.level(down, up)).id for down, up in ((50, None), (20, 5), (30, 10))]
        self.user_ids = await self.world.users(8)
        for user_id in self.user_ids:
            for group_id in self.pick(self.group_ids, 0, 2):
                await join_group(group_id, [user_id])

    async def run(self, steps: int) -> None:
        await self.build()
        await self.quiesce()
        names = [name for name, _ in OPERATIONS]
        weights = [weight for _, weight in OPERATIONS]
        for self.step in range(1, steps + 1):
            name = self.rng.choices(names, weights)[0]
            self.delivered = False
            self.log.append(f"{self.step}: {await getattr(self, name)()}")
            await self.check_step()
            if self.step % CHECK_EVERY == 0:
                await self.quiesce()
        await self.quiesce()

    async def check_step(self) -> None:
        derived = await self.derived()
        problems = []
        both = derived.personal & derived.capped
        if both:
            problems.append(f"I1: users {sorted(both)} hold a personal level and a group-cap row")
        governed = {user_id for user_id, _ in derived.members} - derived.personal
        if derived.capped != governed:
            problems.append(f"I3: group-cap rows {sorted(derived.capped)} but governed members {sorted(governed)}")
        await self.observe()
        if self.delivered:
            await self.check_applied()
        if problems or self.violations:
            self.fail(problems + self.violations)

    async def observe(self) -> None:
        async with self.session() as db:
            await consistent_reads(db)
            covered = await read_coverage(db, self.user_ids, self.world.rule_ids, self.node_ids)
        capped = {node_id: set(node.model.enforced()) for node_id, node in self.nodes.items()}
        if self.previous is not None:
            covered_before, capped_before = self.previous
            for node_id in self.node_ids:
                lost = sorted((capped_before[node_id] & covered_before[node_id] & covered[node_id]) - capped[node_id])
                if lost:
                    self.violations.append(f"node {node_id} dropped the caps of users {lost} that stayed covered")
        self.previous = (covered, capped)

    async def check_applied(self) -> None:
        for user_id, view in (await self.views()).items():
            for row in view.per_node:
                if row.node_id not in self.nodes or row.state != CapState.applied:
                    continue
                cap = row.effective
                wanted = UNCAPPED if cap is None else wire(cap.down_mbps, cap.up_mbps, cap.inbound_tags)
                held = self.nodes[row.node_id].model.enforcing(str(user_id))
                if held != wanted:
                    self.violations.append(
                        f"user {user_id} reads applied on node {row.node_id} for {wanted} while the node holds {held}"
                    )

    async def problems(self) -> list[str]:
        expected = expected_caps(await self.truth(), self.node_ids, self.fleet.clock)
        found = []
        for node_id in self.node_ids:
            model = self.nodes[node_id].model
            if model.scoped() != expected[node_id]:
                found.append(f"node {node_id} holds {model.scoped()} where rows and clock ask for {expected[node_id]}")
            if model.enforced() != {email: cap[:2] for email, cap in expected[node_id].items()}:
                found.append(f"node {node_id} enforces {model.enforced()}")
        found.extend(
            f"user {user_id} reads {row.state} on node {row.node_id}: {row.reason}"
            for user_id, view in (await self.views()).items()
            for row in view.per_node
            if row.node_id in self.nodes and row.state != CapState.applied
        )
        return found

    async def quiesce(self) -> None:
        for node in self.nodes.values():
            node.calm()
        self.log.append(f"{self.step}: quiesce, {await self.push_deferred()}")
        for ticks in QUIET_TICKS:
            self.fleet.ticks += ticks
            await self.round()
            await self.observe()
            await self.check_applied()
            if self.violations:
                self.fail(self.violations)
            if not await self.problems():
                break
        found = await self.problems()
        found.extend(invariant_failures(await self.truth(), await self.derived(), self.fleet.clock))
        if found:
            self.fail(found)

    async def round(self) -> str:
        self.delivered = True
        await rules_crud.refresh(self.fleet.clock)
        await speed_push.run_speed_reconcile()
        return "round"

    def draft(self, name: str | None = None) -> RuleDraft:
        rng = self.rng
        nodes = None if rng.random() < 0.5 else frozenset(self.pick(self.node_ids, 1, len(self.node_ids)))
        tags = () if rng.random() < 0.6 else tuple(sorted(self.pick(TAGS, 1, len(TAGS))))
        mode, start, end, days = ALWAYS, None, None, EVERY_DAY
        if rng.random() < 0.65:
            mode = WINDOW
            start = rng.randrange(48) * 30
            end = (start + rng.randrange(1, 48) * 30) % 1440
            days = EVERY_DAY if rng.random() < 0.7 else rng.randrange(1, 128)
        return RuleDraft(
            name=name or unique_name("model"),
            level_id=rng.choice(self.level_ids),
            group_ids=tuple(sorted(self.pick(self.group_ids, 1, 2))),
            scope=speed_crud.Scope(nodes, tags),
            schedule_mode=mode,
            window_start_minute=start,
            window_end_minute=end,
            days_mask=days,
            timezone=rng.choice(ZONES),
            enabled=rng.random() < 0.9,
        )

    async def write_rule(self, rule_id: int, draft: RuleDraft) -> None:
        async with self.session() as db:
            await begin_immediate_if_sqlite(db)
            await rules_crud.update_rule(db, rule_id, draft, self.fleet.clock)
            await db.commit()
        self.drafts[rule_id] = draft

    async def create_rule(self) -> str:
        if len(self.drafts) >= MAX_RULES:
            return await self.edit_rule()
        draft = self.draft()
        async with self.session() as db:
            await begin_immediate_if_sqlite(db)
            rule = await rules_crud.create_rule(db, draft, self.fleet.clock)
            rule_id = rule.id
            await db.commit()
        self.world.track(rule_id)
        self.drafts[rule_id] = draft
        return f"create rule {rule_id}: {_draft_text(draft)}"

    async def edit_rule(self) -> str:
        if not self.drafts:
            return await self.create_rule()
        rule_id = self.rng.choice(sorted(self.drafts))
        draft = self.draft(self.drafts[rule_id].name)
        await self.write_rule(rule_id, draft)
        return f"edit rule {rule_id}: {_draft_text(draft)}"

    async def pause_rule(self) -> str:
        if not self.drafts:
            return await self.create_rule()
        rule_id = self.rng.choice(sorted(self.drafts))
        draft = replace(self.drafts[rule_id], enabled=not self.drafts[rule_id].enabled)
        await self.write_rule(rule_id, draft)
        return f"{'resume' if draft.enabled else 'pause'} rule {rule_id}"

    async def delete_rule(self) -> str:
        if not self.drafts:
            return await self.create_rule()
        rule_id = self.rng.choice(sorted(self.drafts))
        async with self.session() as db:
            await begin_immediate_if_sqlite(db)
            await rules_crud.delete_rule(db, rule_id)
            await db.commit()
        del self.drafts[rule_id]
        return f"delete rule {rule_id}"

    async def add_groups(self) -> str:
        group_id = self.rng.choice(self.group_ids)
        users = set(self.pick(self.alive(), 1, 3))
        async with self.session() as db:
            await begin_immediate_if_sqlite(db)
            await bulk_crud.add_groups_to_users(db, BulkGroup(group_ids={group_id}, users=users))
            await db.commit()
        return f"add_groups_to_users group {group_id} users {sorted(users)}"

    async def remove_groups(self) -> str:
        group_id = self.rng.choice(self.group_ids)
        users = set(self.pick(self.alive(), 1, 3))
        async with self.session() as db:
            await begin_immediate_if_sqlite(db)
            await bulk_crud.remove_groups_from_users(db, BulkGroup(group_ids={group_id}, users=users))
            await db.commit()
        return f"remove_groups_from_users group {group_id} users {sorted(users)}"

    async def modify_user(self) -> str:
        user_id = self.rng.choice(self.alive())
        groups = sorted(self.pick(self.group_ids, 0, 2))
        async with self.session() as db:
            await begin_immediate_if_sqlite(db)
            user = await user_crud.get_user_by_id(db, user_id)
            await user_crud.modify_user(db, user, UserModify(group_ids=groups))
        return f"modify_user {user_id} groups {groups}"

    async def create_user(self) -> str:
        if len(self.alive()) >= MAX_USERS:
            return await self.modify_user()
        group_ids = sorted(self.pick(self.group_ids, 1, 2))
        async with self.session() as db:
            await begin_immediate_if_sqlite(db)
            groups = list((await db.execute(select(Group).where(Group.id.in_(group_ids)))).scalars())
            user = await user_crud.create_user(
                db, UserCreate(username=unique_name("modeluser"), group_ids=group_ids), groups, None
            )
            user_id = user.id
        self.removed.discard(user_id)
        if user_id not in self.user_ids:
            self.user_ids.append(user_id)
            self.fleet.user_ids.append(user_id)
        return f"create_user {user_id} groups {group_ids}"

    async def remove_user(self) -> str:
        if len(self.alive()) <= MIN_USERS:
            return await self.create_user()
        user_id = self.rng.choice(self.alive())
        async with self.session() as db:
            await begin_immediate_if_sqlite(db)
            await user_crud.remove_user(db, await user_crud.get_user_by_id(db, user_id))
        self.removed.add(user_id)
        return f"remove_user {user_id}"

    def scope(self) -> speed_crud.Scope:
        nodes = None if self.rng.random() < 0.6 else frozenset(self.pick(self.node_ids, 1, len(self.node_ids)))
        tags = () if self.rng.random() < 0.7 else tuple(sorted(self.pick(TAGS, 1, len(TAGS))))
        return speed_crud.Scope(nodes, tags)

    async def personal(self, user_id: int, level_id: int | None, scope: speed_crud.Scope) -> str:
        async with self.session() as db:
            await begin_immediate_if_sqlite(db)
            level = None if level_id is None else await speed_crud.get_level(db, level_id)
            plans = await speed_crud.assign_level(db, user_id, level, scope)
            await db.commit()
        return await self.deliver(plans)

    async def deliver(self, plans) -> str:
        if not plans:
            return "nothing to push"
        roll = self.rng.random()
        if roll < 0.6:
            self.delivered = True
            await speed_push.push_entries(plans)
            return "pushed"
        if roll < 0.85:
            self.deferred.extend(plans)
            return "push deferred"
        return "push lost"

    async def push_deferred(self) -> str:
        plans, self.deferred = self.deferred, []
        if plans:
            self.delivered = True
            await speed_push.push_entries(plans)
            self.previous = None
        return f"late push of {len(plans)} plan(s)"

    async def assign(self) -> str:
        user_id = self.rng.choice(self.alive())
        level_id = self.rng.choice(self.level_ids)
        scope = self.scope()
        return f"assign level {level_id} to user {user_id} on {_scope_text(scope)}: {await self.personal(user_id, level_id, scope)}"

    async def assign_matching(self) -> str:
        if not self.drafts:
            return await self.assign()
        rule_id = self.rng.choice(sorted(self.drafts))
        draft = self.drafts[rule_id]
        truth = await self.truth()
        members = sorted(
            user_id for user_id, group_id in truth.memberships if group_id in draft.group_ids and user_id in truth.users
        )
        if not members:
            return await self.assign()
        user_id = self.rng.choice(members)
        pushed = await self.personal(user_id, draft.level_id, draft.scope)
        return f"assign rule {rule_id}'s own level and scope to member {user_id}: {pushed}"

    async def clear(self) -> str:
        truth = await self.truth()
        personal = sorted(user_id for user_id in truth.personal if user_id in truth.users)
        if not personal:
            return await self.assign()
        user_id = self.rng.choice(personal)
        return (
            f"clear the personal level of user {user_id}: {await self.personal(user_id, None, speed_crud.EVERYWHERE)}"
        )

    async def level_edit(self) -> str:
        level_id = self.rng.choice(self.level_ids)
        down = self.rng.choice(DOWN_CHOICES)
        up = self.rng.choice(UP_CHOICES)
        async with self.session() as db:
            await begin_immediate_if_sqlite(db)
            await speed_crud.lock_commit_counter(db)
            level = await speed_crud.get_level(db, level_id, for_update=True)
            changed = (level.down_mbps, level.up_mbps) != (down, up)
            level.down_mbps = down
            level.up_mbps = up
            await db.flush()
            plans, _fanned_out = await speed_crud.restamp_level(db, level) if changed else ([], False)
            await db.commit()
        return f"level {level_id} caps {down}/{up}: {await self.deliver(plans)}"

    async def absorb(self) -> str:
        if not self.drafts:
            return await self.assign_matching()
        rule_id = self.rng.choice(sorted(self.drafts))
        dry_run = self.rng.random() < 0.3
        async with self.session() as db:
            await begin_immediate_if_sqlite(db)
            outcome = await rules_crud.absorb_personal(db, rule_id, dry_run=dry_run, now=self.fleet.clock)
            if dry_run:
                await db.rollback()
            else:
                await db.commit()
        return f"absorb into rule {rule_id} dry_run={dry_run}: moved {outcome.moved} of {outcome.matching}"

    async def jump(self) -> str:
        seconds = float(self.rng.choice(JUMPS))
        windows = [draft for draft in self.drafts.values() if draft.schedule_mode == WINDOW and draft.enabled]
        if windows and self.rng.random() < 0.5:
            change = next_change(self.rng.choice(windows), self.fleet.clock)
            if change is not None:
                seconds = (change - self.fleet.clock).total_seconds() + self.rng.choice((0, 1))
        self.fleet.advance(seconds)
        return f"clock +{seconds:g}s to {self.fleet.clock.isoformat()}"

    async def fault(self) -> str:
        node_id = self.rng.choice(self.node_ids)
        node = self.nodes[node_id]
        kind = self.rng.choice(FAULTS)
        if kind == "lose":
            node.lose_responses += 1
        elif kind == "silent":
            node.answer_nothing += 1
        elif kind == "fail":
            node.fail_next += 1
        elif kind == "duplicate":
            node.duplicate_next += 1
        elif node.seen:
            self.delivered = True
            node.apply(self.rng.choice(node.seen))
            self.previous = None
        return f"node {node_id} fault {kind}"

    async def reconnect(self) -> str:
        node_id = self.rng.choice(self.node_ids)
        bump_connect_generation(node_id)
        return f"node {node_id} reconnects"


@pytest.fixture
async def world(fleet):
    holder = RuleWorld(fleet)
    yield holder
    await holder.close()


@pytest.mark.parametrize("seed", _seeds())
async def test_random_sequences_converge_to_the_rows_and_the_clock_and_keep_every_invariant(world, seed):
    await Model(world, seed).run(STEP_COUNT)
