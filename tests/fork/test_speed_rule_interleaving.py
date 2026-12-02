import asyncio
import contextvars
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta as td
from functools import partial

import pytest
from sqlalchemy import select, text

from app.db.base import begin_immediate_if_sqlite
from app.db.crud import bulk as bulk_crud, user as user_crud
from app.db.models import Group, User, users_groups_association
from app.fork.crud import speed as speed_crud, speed_rules as rules_crud
from app.fork.models.speed import CapState, SpeedLevel, UserSpeedAssignment, user_speed_nodes
from app.fork.models.speed_rules import (
    SpeedRule,
    SpeedRuleMember,
    UserSpeedGroupCap,
    speed_rule_groups,
    speed_rule_nodes,
)
from app.fork.operation import speed_push
from app.fork.operation.node_connect_generation import bump_connect_generation
from app.fork.speed_schedule import Schedule, active_at, next_change
from app.jobs import record_usages
from app.models.group import BulkGroup
from app.models.user import UserCreate, UserModify
from tests.api.helpers import unique_name
from tests.fork.speed_helpers import MBIT, RuleWorld, SpeedNode, bump_counter, local_instant, rule_draft

NOW = local_instant(2026, 12, 2, 7, 50)
WINDOW = ("08:00", "01:00")
FIRST_READ = "first_read"
AFTER_PERSONAL = "after_personal"
AFTER_RULES = "after_rules"
DIFF_AFTER_RULES = "diff_after_rules"
ACKNOWLEDGED = "acknowledged"
SETTLE_ROUNDS = 4
QUIET_ROUNDS = 3
TICK_SECONDS = 11.0
STABLE_TRIES = 5
UNCAPPED = (0, 0, ())
ADD_GROUPS = "add_groups_to_users"
REMOVE_GROUPS = "remove_groups_from_users"
MODIFY_USER = "modify_user"
CREATE_USER = "create_user"
JOIN_WRITERS = (ADD_GROUPS, MODIFY_USER, CREATE_USER)
LEAVE_WRITERS = (REMOVE_GROUPS, MODIFY_USER)
EVENTS = ("boundary", "rule_edit", "join", "leave", "assign", "clear", "level_edit", "reconnect")
PAIRS = [(first, second) for first in EVENTS for second in EVENTS if first != second]
PAIR_IDS = [f"{first}-then-{second}" for first, second in PAIRS]

_building = contextvars.ContextVar("speed_snapshot_building", default=False)
_diffing = contextvars.ContextVar("speed_diff_building", default=False)


@dataclass(frozen=True)
class RuleTruth:
    rule_id: int
    level_id: int
    group_ids: frozenset[int]
    nodes: frozenset[int] | None
    tags: tuple[str, ...] | None
    schedule: Schedule


@dataclass(frozen=True)
class PersonalTruth:
    level_id: int
    nodes: frozenset[int] | None
    tags: tuple[str, ...]


@dataclass(frozen=True)
class Truth:
    users: frozenset[int]
    memberships: frozenset[tuple[int, int]]
    rules: tuple[RuleTruth, ...]
    levels: dict[int, tuple[int, int | None]]
    personal: dict[int, PersonalTruth]


@dataclass(frozen=True)
class Derived:
    members: frozenset[tuple[int, int]]
    capped: frozenset[int]
    personal: frozenset[int]
    active: dict[int, bool]


def wire(down: int, up: int | None, tags) -> tuple[int, int, tuple[str, ...]]:
    return down * MBIT, (up or 0) * MBIT, tuple(tags)


def _merged(levels, rules) -> tuple[int, int, tuple[str, ...]]:
    uploads = [levels[rule.level_id][1] for rule in rules if levels[rule.level_id][1] is not None]
    if any(rule.tags is None for rule in rules):
        tags: tuple[str, ...] = ()
    else:
        tags = tuple(sorted({tag for rule in rules for tag in rule.tags}))
    return wire(min(levels[rule.level_id][0] for rule in rules), min(uploads) if uploads else None, tags)


def _groups_of(truth: Truth) -> dict[int, set[int]]:
    found: dict[int, set[int]] = defaultdict(set)
    for user_id, group_id in truth.memberships:
        found[user_id].add(group_id)
    return found


def expected_caps(truth: Truth, node_ids, instant) -> dict[int, dict[str, tuple[int, int, tuple[str, ...]]]]:
    groups_of = _groups_of(truth)
    live = [rule for rule in truth.rules if active_at(rule.schedule, instant)]
    caps: dict[int, dict[str, tuple[int, int, tuple[str, ...]]]] = {node_id: {} for node_id in node_ids}
    for user_id in sorted(truth.users):
        own = truth.personal.get(user_id)
        for node_id in node_ids:
            if own is not None:
                if own.nodes is None or node_id in own.nodes:
                    caps[node_id][str(user_id)] = wire(*truth.levels[own.level_id], own.tags)
                continue
            covering = [
                rule
                for rule in live
                if rule.group_ids & groups_of[user_id] and (rule.nodes is None or node_id in rule.nodes)
            ]
            if covering:
                caps[node_id][str(user_id)] = _merged(truth.levels, covering)
    return caps


def invariant_failures(truth: Truth, derived: Derived, instant) -> list[str]:
    failures = []
    both = derived.personal & derived.capped
    if both:
        failures.append(f"I1: users {sorted(both)} hold a personal level and a group-cap row")
    groups_of = _groups_of(truth)
    pairs = {
        (user_id, rule.rule_id)
        for rule in truth.rules
        for user_id in truth.users
        if rule.group_ids & groups_of[user_id]
    }
    if derived.members != pairs:
        failures.append(
            f"I2: member rows miss {sorted(pairs - derived.members)} and hold {sorted(derived.members - pairs)} extra"
        )
    governed = {user_id for user_id, _ in derived.members} - derived.personal
    if derived.capped != governed:
        failures.append(
            f"I3: group-cap rows miss {sorted(governed - derived.capped)} and hold {sorted(derived.capped - governed)}"
        )
    for rule in truth.rules:
        wanted = active_at(rule.schedule, instant)
        if derived.active.get(rule.rule_id) != wanted:
            failures.append(
                f"I4: rule {rule.rule_id} stores active={derived.active.get(rule.rule_id)}, the clock says {wanted}"
            )
    return failures


async def consistent_reads(db) -> None:
    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        await db.execute(text("BEGIN"))
    elif dialect == "postgresql":
        await db.connection(execution_options={"isolation_level": "REPEATABLE READ"})


async def read_truth(db, user_ids, rule_ids, level_ids) -> Truth:
    users = sorted(user_ids)
    rules = sorted(rule_ids)
    present = frozenset((await db.execute(select(User.id).where(User.id.in_(users)))).scalars())
    memberships = frozenset(
        (user_id, group_id)
        for user_id, group_id in (
            await db.execute(
                select(users_groups_association.c.user_id, users_groups_association.c.groups_id).where(
                    users_groups_association.c.user_id.in_(users)
                )
            )
        ).all()
    )
    rule_groups: dict[int, set[int]] = defaultdict(set)
    for rule_id, group_id in (
        await db.execute(
            select(speed_rule_groups.c.rule_id, speed_rule_groups.c.group_id).where(
                speed_rule_groups.c.rule_id.in_(rules)
            )
        )
    ).all():
        rule_groups[rule_id].add(group_id)
    rule_nodes: dict[int, set[int]] = defaultdict(set)
    for rule_id, node_id in (
        await db.execute(
            select(speed_rule_nodes.c.rule_id, speed_rule_nodes.c.node_id).where(speed_rule_nodes.c.rule_id.in_(rules))
        )
    ).all():
        rule_nodes[rule_id].add(node_id)
    defined = tuple(
        RuleTruth(
            rule_id,
            level_id,
            frozenset(rule_groups[rule_id]),
            frozenset(rule_nodes[rule_id]) if limited else None,
            None if tags is None else tuple(sorted(set(tags))),
            Schedule(mode, start, end, days, zone, bool(enabled)),
        )
        for rule_id, level_id, limited, tags, mode, start, end, days, zone, enabled in (
            await db.execute(
                select(
                    SpeedRule.id,
                    SpeedRule.level_id,
                    SpeedRule.nodes_limited,
                    SpeedRule.inbound_tags,
                    SpeedRule.schedule_mode,
                    SpeedRule.window_start_minute,
                    SpeedRule.window_end_minute,
                    SpeedRule.days_mask,
                    SpeedRule.timezone,
                    SpeedRule.enabled,
                )
                .where(SpeedRule.id.in_(rules))
                .order_by(SpeedRule.id)
            )
        ).all()
    )
    levels = {
        level_id: (down, up)
        for level_id, down, up in (
            await db.execute(
                select(SpeedLevel.id, SpeedLevel.down_mbps, SpeedLevel.up_mbps).where(
                    SpeedLevel.id.in_(sorted(level_ids))
                )
            )
        ).all()
    }
    chosen: dict[int, set[int]] = defaultdict(set)
    for user_id, node_id in (
        await db.execute(
            select(user_speed_nodes.c.user_id, user_speed_nodes.c.node_id).where(user_speed_nodes.c.user_id.in_(users))
        )
    ).all():
        chosen[user_id].add(node_id)
    personal = {
        user_id: PersonalTruth(
            level_id, frozenset(chosen[user_id]) if limited else None, tuple(sorted(set(tags or ())))
        )
        for user_id, level_id, limited, tags in (
            await db.execute(
                select(
                    UserSpeedAssignment.user_id,
                    UserSpeedAssignment.level_id,
                    UserSpeedAssignment.nodes_limited,
                    UserSpeedAssignment.inbound_tags,
                ).where(UserSpeedAssignment.user_id.in_(users))
            )
        ).all()
    }
    return Truth(present, memberships, defined, levels, personal)


async def read_derived(db, user_ids, rule_ids) -> Derived:
    users = sorted(user_ids)
    members = frozenset(
        (user_id, rule_id)
        for user_id, rule_id in (
            await db.execute(
                select(SpeedRuleMember.user_id, SpeedRuleMember.rule_id).where(SpeedRuleMember.user_id.in_(users))
            )
        ).all()
    )
    capped = frozenset(
        (await db.execute(select(UserSpeedGroupCap.user_id).where(UserSpeedGroupCap.user_id.in_(users)))).scalars()
    )
    personal = frozenset(
        (await db.execute(select(UserSpeedAssignment.user_id).where(UserSpeedAssignment.user_id.in_(users)))).scalars()
    )
    active = {
        rule_id: bool(stored)
        for rule_id, stored in (
            await db.execute(select(SpeedRule.id, SpeedRule.active).where(SpeedRule.id.in_(sorted(rule_ids))))
        ).all()
    }
    return Derived(members, capped, personal, active)


class Hooks:
    def __init__(self, monkeypatch):
        self.armed: dict[str, list] = {}
        self.fired: list[str] = []
        self.first_read_done = False
        self.target: int | None = None
        self.building_node: int | None = None
        monkeypatch.setattr(speed_crud, "speed_snapshot", self._snapshot(speed_crud.speed_snapshot))
        monkeypatch.setattr(speed_crud, "read_commit_revision", self._after_first_read(speed_crud.read_commit_revision))
        monkeypatch.setattr(speed_crud, "_cap_entries", self._after_first_read(speed_crud._cap_entries))
        monkeypatch.setattr(speed_crud, "pending_for_node", self._pending(speed_crud.pending_for_node))
        monkeypatch.setattr(speed_crud, "rule_states", self._rule_states(speed_crud.rule_states))
        monkeypatch.setattr(speed_crud, "_group_entries", self._before(speed_crud._group_entries, AFTER_RULES))

    def arm(self, armed: dict, target: int | None = None) -> None:
        self.armed = {point: list(events) for point, events in armed.items() if events}
        self.target = target

    def pending(self) -> list[str]:
        return [f"{name}@{point}" for point, events in self.armed.items() for name, _ in events]

    async def fire(self, point: str) -> None:
        if point != ACKNOWLEDGED and self.target is not None and self.building_node != self.target:
            return
        events = self.armed.pop(point, None)
        if not events:
            return
        building = _building.set(False)
        diffing = _diffing.set(False)
        try:
            for name, event in events:
                await event()
                self.fired.append(f"{name}@{point}")
        finally:
            _diffing.reset(diffing)
            _building.reset(building)

    async def acknowledging(self, node_id: int) -> None:
        if list(self.armed) == [ACKNOWLEDGED] and self.target in (None, node_id):
            await self.fire(ACKNOWLEDGED)

    def _snapshot(self, build):
        async def building(db, node_id):
            self.first_read_done = False
            self.building_node = node_id
            token = _building.set(True)
            try:
                return await build(db, node_id)
            finally:
                _building.reset(token)

        return building

    def _pending(self, build):
        async def pending(db, node_id, *args, **kwargs):
            self.building_node = node_id
            token = _diffing.set(True)
            try:
                return await build(db, node_id, *args, **kwargs)
            finally:
                _diffing.reset(token)

        return pending

    def _rule_states(self, read):
        async def states(*args, **kwargs):
            if _building.get():
                await self.fire(AFTER_PERSONAL)
            found = await read(*args, **kwargs)
            if _diffing.get():
                await self.fire(DIFF_AFTER_RULES)
            return found

        return states

    def _after_first_read(self, read):
        async def first(*args, **kwargs):
            result = await read(*args, **kwargs)
            if _building.get() and not self.first_read_done:
                self.first_read_done = True
                await self.fire(FIRST_READ)
            return result

        return first

    def _before(self, read, point: str):
        async def before(*args, **kwargs):
            if _building.get():
                await self.fire(point)
            return await read(*args, **kwargs)

        return before


class WatchedNode(SpeedNode):
    def __init__(self, scene, node_id: int):
        super().__init__()
        self.scene = scene
        self.node_id = node_id

    async def set_user_speeds(self, request, timeout=None):
        try:
            return await super().set_user_speeds(request, timeout)
        finally:
            self.scene.applies += 1
            await self.scene.node_applied(self.node_id, request.replace_all)


class Scene:
    def __init__(self, world: RuleWorld, hooks: Hooks, monkeypatch):
        self.world = world
        self.fleet = world.fleet
        self.hooks = hooks
        self.tasks: list[asyncio.Task] = []
        self.violations: list[str] = []
        self.previous: tuple[dict, dict] | None = None
        self.applies = 0
        self.observing = asyncio.Lock()
        self.user_ids: list[int] = []
        self.level_ids: list[int] = []
        self.node_ids: list[int] = []
        self.nodes: dict[int, WatchedNode] = {}
        self.join_writer = ADD_GROUPS
        self.leave_writer = REMOVE_GROUPS
        recorded = speed_push._record

        async def record_then_check(node_id, outcomes):
            await recorded(node_id, outcomes)
            await self.check_applied(f"recorded on node {node_id}")

        monkeypatch.setattr(speed_push, "_record", record_then_check)

    def session(self):
        return speed_push.GetDB.sessions()

    def track_user(self, user_id: int) -> None:
        self.user_ids.append(user_id)
        self.fleet.user_ids.append(user_id)

    def spawn(self, step) -> None:
        self.tasks.append(asyncio.create_task(step))

    def events(self, names) -> list:
        return [(name, getattr(self, name)) for name in names]

    async def truth(self) -> Truth:
        async with self.session() as db:
            await consistent_reads(db)
            return await read_truth(db, self.user_ids, self.world.rule_ids, self.level_ids)

    async def derived(self) -> Derived:
        async with self.session() as db:
            await consistent_reads(db)
            return await read_derived(db, self.user_ids, self.world.rule_ids)

    async def expected(self) -> dict[int, dict[str, tuple[int, int, tuple[str, ...]]]]:
        return expected_caps(await self.truth(), self.node_ids, self.fleet.clock)

    async def invariant_failures(self) -> list[str]:
        return invariant_failures(await self.truth(), await self.derived(), self.fleet.clock)

    async def views(self) -> dict:
        async with self.session() as db:
            await consistent_reads(db)
            return {
                user_id: await speed_crud.user_cap_view(db, user_id, {}, self.fleet.clock)
                for user_id in list(self.user_ids)
            }

    async def observe(self, label: str) -> None:
        async with self.observing:
            expected = await self.expected()
            capped = {node_id: set(node.model.enforced()) for node_id, node in self.nodes.items()}
            covered = {node_id: set(caps) for node_id, caps in expected.items()}
            if self.previous is not None:
                covered_before, capped_before = self.previous
                for node_id in self.node_ids:
                    kept = capped_before[node_id] & covered_before[node_id] & covered[node_id]
                    lost = sorted(kept - capped[node_id])
                    if lost:
                        self.violations.append(
                            f"{label}: node {node_id} dropped the caps of users {lost} although they stayed covered"
                        )
            self.previous = (covered, capped)

    async def check_applied(self, label: str) -> None:
        for _ in range(STABLE_TRIES):
            applies = self.applies
            views = await self.views()
            if applies == self.applies:
                break
        else:
            return
        for user_id, view in views.items():
            for row in view.per_node:
                if row.node_id not in self.nodes or row.state != CapState.applied:
                    continue
                cap = row.effective
                wanted = UNCAPPED if cap is None else wire(cap.down_mbps, cap.up_mbps, cap.inbound_tags)
                held = self.nodes[row.node_id].model.enforcing(str(user_id))
                if held != wanted:
                    self.violations.append(
                        f"{label}: user {user_id} reads applied on node {row.node_id} for {wanted} "
                        f"while the node holds {held}"
                    )

    async def unapplied(self) -> list[str]:
        return [
            f"user {user_id} reads {row.state} on node {row.node_id}: {row.reason}"
            for user_id, view in (await self.views()).items()
            for row in view.per_node
            if row.node_id in self.nodes and row.state != CapState.applied
        ]

    async def problems(self) -> list[str]:
        expected = await self.expected()
        found = []
        for node_id in self.node_ids:
            model = self.nodes[node_id].model
            if model.scoped() != expected[node_id]:
                found.append(f"node {node_id} holds {model.scoped()} where rows and clock ask for {expected[node_id]}")
            if model.enforced() != {email: cap[:2] for email, cap in expected[node_id].items()}:
                found.append(f"node {node_id} enforces {model.enforced()}")
        found.extend(await self.unapplied())
        return found

    async def node_applied(self, node_id: int, replace_all: bool) -> None:
        await self.observe(f"node {node_id} applied a {'snapshot' if replace_all else 'diff'}")
        if replace_all:
            await self.hooks.acknowledging(node_id)

    async def drain(self) -> None:
        while self.tasks:
            running = list(self.tasks)
            self.tasks.clear()
            await asyncio.gather(*running)

    async def round(self) -> None:
        await rules_crud.refresh(self.fleet.clock)
        await speed_push.run_speed_reconcile()
        await self.drain()
        await self.observe("round end")
        await self.check_applied("round end")

    async def settle(self) -> list[str]:
        for _ in range(SETTLE_ROUNDS):
            await self.round()
            if not await self.problems():
                return []
        return await self.problems()

    async def build(self) -> None:
        world = self.world
        self.fleet.clock = NOW
        await bump_counter()
        self.ga = await world.group()
        self.gb = await world.group()
        self.n1, self.n2 = await world.nodes(2)
        self.node_ids = [self.n1, self.n2]
        self.nodes = {node_id: WatchedNode(self, node_id) for node_id in self.node_ids}
        self.fleet.install(self.nodes)
        self.l50 = await world.level(50)
        self.l20 = await world.level(20, 5)
        self.l30 = await world.level(30)
        self.level_ids = [self.l50.id, self.l20.id, self.l30.id]
        self.grouped = await world.users(2, self.ga)
        self.leaver, self.assignee, self.cleared, self.personal = await world.users(4, self.ga)
        (self.outsider,) = await world.users(1, self.gb)
        self.user_ids = [*self.grouped, self.leaver, self.assignee, self.cleared, self.personal, self.outsider]
        await self.personal_change(self.cleared, self.l30, push=False)
        await self.personal_change(self.personal, self.l20, speed_crud.Scope(frozenset({self.n1}), ("t1",)), push=False)
        self.r1_name = unique_name("everywhere")
        self.r1 = await world.rule(rule_draft(self.l50.id, [self.ga], name=self.r1_name), NOW)
        self.r2 = await world.rule(rule_draft(self.l20.id, [self.ga], nodes=[self.n2], window=WINDOW), NOW)
        self.window = next(rule.schedule for rule in (await self.truth()).rules if rule.rule_id == self.r2)
        unsettled = await self.settle()
        assert not unsettled, unsettled
        assert not self.violations, self.violations

    async def refresh_elsewhere(self) -> None:
        await record_usages.run_in_retried_transaction(partial(rules_crud._apply_refresh, now=self.fleet.clock))

    async def personal_change(self, user_id: int, level, scope=speed_crud.EVERYWHERE, *, push: bool = True) -> None:
        async with self.session() as db:
            await begin_immediate_if_sqlite(db)
            plans = await speed_crud.assign_level(db, user_id, level, scope)
            await db.commit()
        if push and plans:
            self.spawn(speed_push.push_entries(plans))

    async def delete_rule(self, rule_id: int) -> None:
        async with self.session() as db:
            await begin_immediate_if_sqlite(db)
            await rules_crud.delete_rule(db, rule_id)
            await db.commit()

    async def boundary(self) -> None:
        self.fleet.clock = next_change(self.window, self.fleet.clock) + td(seconds=1)
        await self.refresh_elsewhere()
        await self.observe("boundary")

    async def rule_edit(self) -> None:
        draft = rule_draft(self.l30.id, [self.ga, self.gb], name=self.r1_name)
        async with self.session() as db:
            await begin_immediate_if_sqlite(db)
            await rules_crud.update_rule(db, self.r1, draft, self.fleet.clock)
            await db.commit()
        await self.observe("rule edit")

    async def join(self) -> None:
        async with self.session() as db:
            await begin_immediate_if_sqlite(db)
            if self.join_writer == ADD_GROUPS:
                await bulk_crud.add_groups_to_users(db, BulkGroup(group_ids={self.ga}, users={self.outsider}))
                await db.commit()
            elif self.join_writer == MODIFY_USER:
                user = await user_crud.get_user_by_id(db, self.outsider)
                await user_crud.modify_user(db, user, UserModify(group_ids=[self.ga, self.gb]))
            else:
                groups = list((await db.execute(select(Group).where(Group.id == self.ga))).scalars())
                user = await user_crud.create_user(
                    db, UserCreate(username=unique_name("joiner"), group_ids=[self.ga]), groups, None
                )
                self.track_user(user.id)
        await self.refresh_elsewhere()
        await self.observe(f"join through {self.join_writer}")

    async def leave(self) -> None:
        async with self.session() as db:
            await begin_immediate_if_sqlite(db)
            if self.leave_writer == REMOVE_GROUPS:
                await bulk_crud.remove_groups_from_users(db, BulkGroup(group_ids={self.ga}, users={self.leaver}))
                await db.commit()
            else:
                user = await user_crud.get_user_by_id(db, self.leaver)
                await user_crud.modify_user(db, user, UserModify(group_ids=[self.gb]))
        await self.refresh_elsewhere()
        await self.observe(f"leave through {self.leave_writer}")

    async def assign(self) -> None:
        await self.personal_change(self.assignee, self.l50, speed_crud.Scope(frozenset({self.n1}), ()))
        await self.observe("personal assign")

    async def clear(self) -> None:
        await self.personal_change(self.cleared, None)
        await self.observe("personal clear")

    async def level_edit(self) -> None:
        async with self.session() as db:
            await begin_immediate_if_sqlite(db)
            await speed_crud.lock_commit_counter(db)
            level = await speed_crud.get_level(db, self.l50.id, for_update=True)
            level.down_mbps = 40
            level.up_mbps = 8
            await db.flush()
            plans, _fanned_out = await speed_crud.restamp_level(db, level)
            await db.commit()
        if plans:
            self.spawn(speed_push.push_entries(plans))
        await self.observe("level caps edit")

    async def reconnect(self) -> None:
        bump_connect_generation(self.n1)
        await self.observe("node reconnect")


@pytest.fixture
async def scene(fleet, monkeypatch):
    world = RuleWorld(fleet)
    holder = Scene(world, Hooks(monkeypatch), monkeypatch)
    try:
        yield holder
    finally:
        await asyncio.gather(*holder.tasks, return_exceptions=True)
        await world.close()


async def play(scene: Scene, armed: dict[str, list[str]], target: int | None = None, *, snapshot: bool = True) -> None:
    await scene.build()
    if snapshot:
        for node_id in scene.node_ids:
            speed_push.request_speed_reconcile(node_id)
    chosen = None if target is None else scene.node_ids[target]
    scene.hooks.arm({point: scene.events(names) for point, names in armed.items()}, chosen)
    await scene.round()
    assert not scene.hooks.pending(), f"never ran {scene.hooks.pending()}"
    await scene.round()
    first = await scene.problems()
    for _ in range(QUIET_ROUNDS):
        scene.fleet.ticks += TICK_SECONDS
        await scene.round()
    quiet = await scene.problems()
    failures = await scene.invariant_failures()
    report = {
        "fired": scene.hooks.fired,
        "after the first round that starts after the changes": first,
        "after quiet rounds": quiet,
        "invariants": failures,
        "while running": scene.violations,
    }
    assert not (first or quiet or failures or scene.violations), report


def _writers(scene: Scene, index: int) -> None:
    scene.join_writer = JOIN_WRITERS[index % len(JOIN_WRITERS)]
    scene.leave_writer = LEAVE_WRITERS[index % len(LEAVE_WRITERS)]


def _pair_target(first: str, second: str) -> int:
    return 0 if EVENTS.index(first) < EVENTS.index(second) else 1


@pytest.mark.parametrize("target", [0, 1], ids=["first-node", "second-node"])
@pytest.mark.parametrize("event", EVENTS)
async def test_a_change_committed_between_the_counter_read_and_the_state_read_is_never_lost(scene, event, target):
    await play(scene, {FIRST_READ: [event]}, target)


@pytest.mark.parametrize(("index", "first", "second"), [(i, *pair) for i, pair in enumerate(PAIRS)], ids=PAIR_IDS)
async def test_two_changes_inside_one_snapshot_window_in_either_order_are_never_lost(scene, index, first, second):
    _writers(scene, index)
    await play(scene, {FIRST_READ: [first, second]}, _pair_target(first, second))


@pytest.mark.parametrize(("index", "first", "second"), [(i, *pair) for i, pair in enumerate(PAIRS)], ids=PAIR_IDS)
async def test_a_change_while_the_node_acknowledges_a_snapshot_holding_another_is_never_lost(
    scene, index, first, second
):
    _writers(scene, index)
    await play(scene, {FIRST_READ: [first], ACKNOWLEDGED: [second]}, _pair_target(first, second))


@pytest.mark.parametrize("writer", JOIN_WRITERS)
async def test_every_upstream_writer_that_adds_a_member_inside_the_window_is_capped(scene, writer):
    scene.join_writer = writer
    await play(scene, {FIRST_READ: ["join"]})


@pytest.mark.parametrize("writer", LEAVE_WRITERS)
async def test_every_upstream_writer_that_removes_a_member_inside_the_window_is_released(scene, writer):
    scene.leave_writer = writer
    await play(scene, {FIRST_READ: ["leave"]})


@pytest.mark.parametrize("target", [0, 1], ids=["first-node", "second-node"])
@pytest.mark.parametrize("point", [AFTER_PERSONAL, AFTER_RULES])
@pytest.mark.parametrize("event", EVENTS)
async def test_a_change_committed_between_two_state_reads_of_one_snapshot_is_never_lost(scene, event, point, target):
    await play(scene, {point: [event]}, target)


@pytest.mark.parametrize("target", [0, 1], ids=["first-node", "second-node"])
@pytest.mark.parametrize("event", EVENTS)
async def test_a_change_committed_between_two_reads_of_a_pending_diff_is_never_lost(scene, event, target):
    await play(scene, {DIFF_AFTER_RULES: [event]}, target, snapshot=False)


async def _first_read(db, user_id: int) -> None:
    await db.execute(select(UserSpeedAssignment.level_id).where(UserSpeedAssignment.user_id == user_id))


@pytest.mark.parametrize("write", ["create_rule", "update_rule"])
async def test_a_personal_assign_between_a_rule_writes_first_read_and_its_lock_leaves_one_source(scene, write):
    await scene.build()
    async with scene.session() as request:
        await _first_read(request, scene.outsider)
        await scene.personal_change(scene.outsider, scene.l30, push=False)
        await begin_immediate_if_sqlite(request)
        if write == "create_rule":
            rule = await rules_crud.create_rule(request, rule_draft(scene.l20.id, [scene.gb]), scene.fleet.clock)
            scene.world.track(rule.id)
        else:
            draft = rule_draft(scene.l50.id, [scene.ga, scene.gb], name=scene.r1_name)
            await rules_crud.update_rule(request, scene.r1, draft, scene.fleet.clock)
        await request.commit()

    derived = await scene.derived()
    assert scene.outsider in derived.personal
    assert scene.outsider not in derived.capped
    assert scene.outsider in {user_id for user_id, _ in derived.members}
    assert await scene.invariant_failures() == []


async def test_absorb_leaves_a_member_whose_personal_level_changed_after_the_requests_first_read(scene):
    await scene.build()
    (target, _) = scene.grouped
    await scene.personal_change(target, scene.l50, push=False)
    async with scene.session() as request:
        await _first_read(request, target)
        await scene.personal_change(target, scene.l30, push=False)
        await begin_immediate_if_sqlite(request)
        outcome = await rules_crud.absorb_personal(request, scene.r1, dry_run=False, now=scene.fleet.clock)
        await request.commit()

    truth = await scene.truth()
    assert outcome.moved == 0
    assert truth.personal[target].level_id == scene.l30.id
    assert target not in (await scene.derived()).capped
    assert await scene.invariant_failures() == []


async def test_a_personal_clear_after_its_only_rule_was_deleted_leaves_no_group_cap_without_members(scene):
    await scene.build()
    only = await scene.world.rule(rule_draft(scene.l20.id, [scene.gb]), scene.fleet.clock)
    await scene.personal_change(scene.outsider, scene.l30, push=False)
    async with scene.session() as request:
        await _first_read(request, scene.outsider)
        await scene.delete_rule(only)
        await begin_immediate_if_sqlite(request)
        await speed_crud.assign_level(request, scene.outsider, None)
        await request.commit()

    derived = await scene.derived()
    assert scene.outsider not in derived.personal
    assert scene.outsider not in derived.capped
    assert scene.outsider not in {user_id for user_id, _ in derived.members}
    assert await scene.invariant_failures() == []
