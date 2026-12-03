import time
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime as dt, timedelta as td
from enum import StrEnum

from sqlalchemy import and_, delete, false, func, insert, not_, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    CoreType,
    Group,
    Node,
    NodeStatus,
    ProxyInbound,
    User,
    inbounds_groups_association,
    users_groups_association,
)
from app.fork.models.node_additional_cores import node_additional_cores_association
from app.fork.models.speed import (
    COUNTER_ROW_ID,
    REASON_LENGTH,
    CapState,
    PerNodeCapStatus,
    SpeedCommitCounter,
    SpeedLevel,
    UserSpeedAssignment,
    user_speed_nodes,
)
from app.fork.models.speed_rules import SpeedRule, SpeedRuleMember, UserSpeedGroupCap, speed_rule_nodes
from app.fork.speed_merge import MergedCap, RuleCap, merge, warnings as merge_warnings
from app.fork.speed_schedule import ZoneUnavailable, active_at, next_change
from app.fork.speed_wire import PushPlan, SpeedEntry, mbps_to_bps, speed_email

BACKOFF_BASE_SECONDS = 30
BACKOFF_MAX_SECONDS = 3600
REMOVAL_PENDING = "the cap removal has not reached this node yet"
NOT_CONFIRMED = "the node has not confirmed this cap yet"
NODE_NOT_CONNECTED = "the node is not connected"
MAIN_CORE_CANNOT_CAP = "the node's main core is {name}, which cannot enforce speed caps"
DEFAULT_CORE_ID = 1
CORE_NAMES = {
    CoreType.wg: "wireguard",
    CoreType.openvpn: "openvpn",
    CoreType.l2tp: "l2tp",
    CoreType.mtproto: "mtproto",
}
XRAY_WIREGUARD = "wireguard (xray)"
SOURCE_PERSONAL = "personal"
SOURCE_GROUP = "group"
SOURCE_NONE = "none"
CONFIRMATION_REFRESH = td(seconds=3600)


class DeliveryResult(StrEnum):
    accepted = "accepted"
    rejected = "rejected"
    transient = "transient"
    unsupported = "unsupported"


@dataclass(frozen=True)
class Outcome:
    user_id: int
    entry: SpeedEntry
    result: DeliveryResult
    reason: str | None = None
    confirmed_revision: int = 0


@dataclass(frozen=True)
class EffectiveCap:
    down_mbps: int
    up_mbps: int | None
    inbound_tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class NodeCapView:
    node_id: int
    node_name: str
    state: CapState
    reason: str | None
    confirmed_at: dt | None
    uncapped_backends: list[str] = field(default_factory=list)
    effective: EffectiveCap | None = None
    from_rules: tuple[int, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class UserRuleView:
    id: int
    name: str
    active_now: bool | None
    active_applied: bool
    next_change_at: dt | None
    overridden: bool


@dataclass(frozen=True)
class CoreReach:
    type: str
    inbounds: frozenset[str]
    wireguard_inbounds: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Scope:
    nodes: frozenset[int] | None = None
    inbound_tags: tuple[str, ...] = ()

    def covers(self, node_id: int) -> bool:
        return self.nodes is None or node_id in self.nodes


EVERYWHERE = Scope()


@dataclass(frozen=True)
class UserCapView:
    level: SpeedLevel | None
    cap_revision: int | None
    per_node: list[NodeCapView]
    scope: Scope | None = None
    source: str = SOURCE_NONE
    rules: list[UserRuleView] = field(default_factory=list)


IN_CHUNK = 500


def chunked(items: Sequence, size: int = IN_CHUNK):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def epoch_microseconds() -> int:
    return time.time_ns() // 1_000


def user_id_of(entry: SpeedEntry) -> int:
    return int(entry.email)


def entry_points(tags) -> tuple[str, ...]:
    return tuple(sorted(set(tags or ())))


def cap_entry(
    user_id: int, revision: int, down_mbps: int, up_mbps: int | None, scope: Scope = EVERYWHERE
) -> SpeedEntry:
    return SpeedEntry(
        speed_email(user_id),
        mbps_to_bps(down_mbps),
        mbps_to_bps(up_mbps),
        revision,
        scope.inbound_tags,
        scope.nodes,
    )


def clear_entry(user_id: int, revision: int) -> SpeedEntry:
    return SpeedEntry(speed_email(user_id), 0, 0, revision)


def group_entry(user_id: int, revision: int, merged: MergedCap | None) -> SpeedEntry:
    if merged is None:
        return clear_entry(user_id, revision)
    return cap_entry(user_id, revision, merged.down_mbps, merged.up_mbps, Scope(None, merged.inbound_tags))


@dataclass(frozen=True)
class RuleState:
    rule_id: int
    down_mbps: int
    up_mbps: int | None
    inbound_tags: tuple[str, ...] | None
    nodes: frozenset[int] | None
    live: bool

    def covers(self, node_id: int) -> bool:
        return self.nodes is None or node_id in self.nodes

    def cap(self) -> RuleCap:
        return RuleCap(self.rule_id, self.down_mbps, self.up_mbps, self.inbound_tags)


def live_covering(states: Mapping[int, RuleState], node_id: int) -> list[int]:
    return sorted(rule_id for rule_id, state in states.items() if state.live and state.covers(node_id))


class MergeCache:
    def __init__(self, states: Mapping[int, RuleState]) -> None:
        self.states = states
        self.merged: dict[frozenset[int], MergedCap | None] = {}

    def __call__(self, rule_ids: Iterable[int]) -> MergedCap | None:
        key = frozenset(rule_ids)
        if key not in self.merged:
            self.merged[key] = merge(self.states[rule_id].cap() for rule_id in key if rule_id in self.states)
        return self.merged[key]


def backoff_seconds(attempts: int) -> int:
    return min(BACKOFF_BASE_SECONDS * 2 ** max(attempts - 1, 0), BACKOFF_MAX_SECONDS)


def _clip(reason: str | None) -> str | None:
    return None if reason is None else reason[:REASON_LENGTH]


def _counter_filter():
    return SpeedCommitCounter.__table__.c.id == COUNTER_ROW_ID


async def read_commit_revision(db: AsyncSession) -> int:
    value = (await db.execute(select(SpeedCommitCounter.value).where(_counter_filter()))).scalar()
    return value or 0


async def read_consistently(db: AsyncSession) -> None:
    if db.get_bind().dialect.name == "sqlite":
        await db.execute(text("BEGIN"))
        return
    await db.connection(execution_options={"isolation_level": "REPEATABLE READ"})


async def lock_commit_counter(db: AsyncSession) -> None:
    await db.execute(select(SpeedCommitCounter.id).where(_counter_filter()).with_for_update())


async def next_commit_revision(db: AsyncSession) -> int:
    table = SpeedCommitCounter.__table__
    bumped = await db.execute(update(table).where(_counter_filter()).values(value=table.c.value + 1))
    if bumped.rowcount == 0:
        first = epoch_microseconds() + 1
        await db.execute(insert(table).values(id=COUNTER_ROW_ID, value=first))
        return first
    return (await db.execute(select(table.c.value).where(_counter_filter()))).scalar_one()


async def set_commit_revision(db: AsyncSession, value: int) -> None:
    table = SpeedCommitCounter.__table__
    changed = await db.execute(update(table).where(_counter_filter()).values(value=value))
    if changed.rowcount == 0:
        await db.execute(insert(table).values(id=COUNTER_ROW_ID, value=value))


async def count_levels(db: AsyncSession) -> int:
    return (await db.execute(select(func.count()).select_from(SpeedLevel))).scalar_one()


async def level_name_taken(db: AsyncSession, name: str, *, exclude_id: int | None = None) -> bool:
    folded = name.casefold()
    rows = await db.execute(select(SpeedLevel.id, SpeedLevel.name))
    return any(level_id != exclude_id and stored.casefold() == folded for level_id, stored in rows.all())


async def add_level(db: AsyncSession, name: str, down_mbps: int, up_mbps: int | None) -> SpeedLevel:
    level = SpeedLevel(name=name, down_mbps=down_mbps, up_mbps=up_mbps)
    db.add(level)
    await db.flush()
    return level


async def get_level(db: AsyncSession, level_id: int, *, for_update: bool = False) -> SpeedLevel | None:
    statement = select(SpeedLevel).where(SpeedLevel.id == level_id).execution_options(populate_existing=True)
    if for_update:
        statement = statement.with_for_update()
    return (await db.execute(statement)).scalar_one_or_none()


async def level_users_count(db: AsyncSession, level_id: int) -> int:
    statement = select(func.count()).select_from(UserSpeedAssignment).where(UserSpeedAssignment.level_id == level_id)
    return (await db.execute(statement)).scalar_one()


async def level_rules_count(db: AsyncSession, level_id: int) -> int:
    statement = select(SpeedRule.id).where(SpeedRule.level_id == level_id).with_for_update()
    return len((await db.execute(statement)).scalars().all())


async def levels_with_counts(db: AsyncSession) -> list[tuple[SpeedLevel, int, int]]:
    users = (
        select(UserSpeedAssignment.level_id, func.count().label("users"))
        .group_by(UserSpeedAssignment.level_id)
        .subquery()
    )
    rules = select(SpeedRule.level_id, func.count().label("rules")).group_by(SpeedRule.level_id).subquery()
    rows = await db.execute(
        select(SpeedLevel, func.coalesce(users.c.users, 0), func.coalesce(rules.c.rules, 0))
        .outerjoin(users, users.c.level_id == SpeedLevel.id)
        .outerjoin(rules, rules.c.level_id == SpeedLevel.id)
        .order_by(SpeedLevel.down_mbps, SpeedLevel.id)
    )
    return [(level, users_using, rules_using) for level, users_using, rules_using in rows.all()]


async def _owe_removal(db: AsyncSession, user_id: int, revision: int) -> None:
    table = PerNodeCapStatus.__table__
    rows = await db.execute(
        select(table.c.node_id, table.c.state).where(table.c.user_id == user_id).order_by(table.c.node_id)
    )
    for node_id, state in rows.all():
        key = and_(table.c.node_id == node_id, table.c.user_id == user_id)
        if state == CapState.not_supported:
            await db.execute(delete(table).where(key))
            continue
        await db.execute(
            update(table)
            .where(key)
            .values(
                state=CapState.not_applied,
                revision=revision,
                reason=REMOVAL_PENDING,
                attempts=0,
                next_attempt_at=None,
            )
        )


async def _scope_nodes(db: AsyncSession, user_ids: Sequence[int], *, for_update: bool = False) -> dict[int, set[int]]:
    found: dict[int, set[int]] = defaultdict(set)
    for chunk in chunked(list(user_ids)):
        statement = select(user_speed_nodes.c.user_id, user_speed_nodes.c.node_id).where(
            user_speed_nodes.c.user_id.in_(chunk)
        )
        if for_update:
            statement = statement.with_for_update()
        for user_id, node_id in (await db.execute(statement)).all():
            found[user_id].add(node_id)
    return found


def _scope_of(nodes_limited: bool, inbound_tags, nodes: set[int]) -> Scope:
    return Scope(frozenset(nodes) if nodes_limited else None, entry_points(inbound_tags))


async def read_scope(db: AsyncSession, row: UserSpeedAssignment, *, for_update: bool = False) -> Scope:
    nodes = (await _scope_nodes(db, [row.user_id], for_update=for_update)).get(row.user_id, set())
    return _scope_of(row.nodes_limited, row.inbound_tags, nodes)


async def _replace_scope_nodes(db: AsyncSession, user_id: int, nodes: frozenset[int] | None) -> None:
    await db.execute(delete(user_speed_nodes).where(user_speed_nodes.c.user_id == user_id))
    if nodes:
        await db.execute(
            insert(user_speed_nodes), [{"user_id": user_id, "node_id": node_id} for node_id in sorted(nodes)]
        )


async def _stamp_group_cap(db: AsyncSession, user_id: int, revision: int) -> None:
    table = UserSpeedGroupCap.__table__
    now = dt.now(UTC)
    stamped = await db.execute(
        update(table).where(table.c.user_id == user_id).values(cap_revision=revision, updated_at=now)
    )
    if stamped.rowcount == 0:
        await db.execute(insert(table).values(user_id=user_id, cap_revision=revision, updated_at=now))


async def _await_confirmation(db: AsyncSession, user_id: int, revision: int) -> None:
    table = PerNodeCapStatus.__table__
    await db.execute(
        update(table)
        .where(table.c.user_id == user_id, table.c.state != CapState.not_supported)
        .values(state=CapState.not_applied, revision=revision, reason=None, attempts=0, next_attempt_at=None)
    )


async def _clear_personal(db: AsyncSession, user_id: int, row: UserSpeedAssignment) -> list[PushPlan]:
    rule_ids = await _member_rules(db, user_id, for_update=True)
    states = await rule_states(db, for_update=True) if rule_ids else {}
    revision = await next_commit_revision(db)
    await db.execute(delete(user_speed_nodes).where(user_speed_nodes.c.user_id == user_id))
    await db.delete(row)
    await db.flush()
    if not rule_ids:
        await _owe_removal(db, user_id, revision)
        return [PushPlan(clear_entry(user_id, revision))]
    await _stamp_group_cap(db, user_id, revision)
    await _await_confirmation(db, user_id, revision)
    fallback, per_node = _group_plan(user_id, revision, rule_ids, states)
    return [PushPlan(fallback, per_node)]


async def assign_level(
    db: AsyncSession, user_id: int, level: SpeedLevel | None, scope: Scope = EVERYWHERE
) -> list[PushPlan]:
    scope = Scope(scope.nodes, entry_points(scope.inbound_tags))
    await lock_commit_counter(db)
    wanted = None
    if level is not None:
        wanted = await get_level(db, level.id, for_update=True)
        if wanted is None:
            raise LookupError(f"speed level {level.id} does not exist")
    row = (
        await db.execute(
            select(UserSpeedAssignment)
            .where(UserSpeedAssignment.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    current = (row.level_id, await read_scope(db, row, for_update=True)) if row is not None else None
    desired = (wanted.id, scope) if wanted is not None else None
    if current == desired:
        return []
    if wanted is None:
        return await _clear_personal(db, user_id, row)
    revision = await next_commit_revision(db)
    await db.execute(delete(UserSpeedGroupCap).where(UserSpeedGroupCap.user_id == user_id))
    stored_tags = list(scope.inbound_tags) or None
    if row is None:
        db.add(
            UserSpeedAssignment(
                user_id=user_id,
                level_id=wanted.id,
                cap_revision=revision,
                nodes_limited=scope.nodes is not None,
                inbound_tags=stored_tags,
            )
        )
    else:
        row.level_id = wanted.id
        row.cap_revision = revision
        row.assigned_at = dt.now(UTC)
        row.nodes_limited = scope.nodes is not None
        row.inbound_tags = stored_tags
    await db.flush()
    await _replace_scope_nodes(db, user_id, scope.nodes)
    return [PushPlan(cap_entry(user_id, revision, wanted.down_mbps, wanted.up_mbps, scope))]


def _level_members(level_id: int):
    return (
        select(SpeedRuleMember.user_id)
        .join(SpeedRule, SpeedRule.id == SpeedRuleMember.rule_id)
        .where(SpeedRule.level_id == level_id)
    )


async def _level_reaches_group_caps(db: AsyncSession, level_id: int) -> bool:
    found = await db.execute(
        select(UserSpeedGroupCap.user_id)
        .join(SpeedRuleMember, SpeedRuleMember.user_id == UserSpeedGroupCap.user_id)
        .join(SpeedRule, SpeedRule.id == SpeedRuleMember.rule_id)
        .where(SpeedRule.level_id == level_id)
        .limit(1)
        .with_for_update()
    )
    return found.first() is not None


async def _restamp_group_caps(db: AsyncSession, level_id: int, revision: int) -> bool:
    from app.fork.crud.speed_rules import raise_fanout

    table = UserSpeedGroupCap.__table__
    restamped = await db.execute(
        update(table)
        .where(table.c.user_id.in_(_level_members(level_id)))
        .values(cap_revision=revision, updated_at=dt.now(UTC))
    )
    if not restamped.rowcount:
        return False
    await raise_fanout(db, revision)
    return True


async def restamp_level(db: AsyncSession, level: SpeedLevel) -> tuple[list[PushPlan], bool]:
    table = UserSpeedAssignment.__table__
    rows = (
        await db.execute(
            select(table.c.user_id, table.c.nodes_limited, table.c.inbound_tags)
            .where(table.c.level_id == level.id)
            .order_by(table.c.user_id)
            .with_for_update()
        )
    ).all()
    grouped = await _level_reaches_group_caps(db, level.id)
    if not rows and not grouped:
        return [], False
    revision = await next_commit_revision(db)
    plans = []
    if rows:
        await db.execute(update(table).where(table.c.level_id == level.id).values(cap_revision=revision))
        nodes = await _scope_nodes(db, [user_id for user_id, _, _ in rows], for_update=True)
        plans = [
            PushPlan(
                cap_entry(
                    user_id,
                    revision,
                    level.down_mbps,
                    level.up_mbps,
                    _scope_of(nodes_limited, inbound_tags, nodes.get(user_id, set())),
                )
            )
            for user_id, nodes_limited, inbound_tags in rows
        ]
    fanned_out = await _restamp_group_caps(db, level.id, revision) if grouped else False
    return plans, fanned_out


def _in_scope(node_id: int):
    chosen = select(user_speed_nodes.c.user_id).where(user_speed_nodes.c.node_id == node_id)
    return or_(UserSpeedAssignment.nodes_limited.is_(False), UserSpeedAssignment.user_id.in_(chosen))


async def rule_states(db: AsyncSession, *, for_update: bool = False) -> dict[int, RuleState]:
    statement = (
        select(
            SpeedRule.id,
            SpeedRule.enabled,
            SpeedRule.active,
            SpeedRule.nodes_limited,
            SpeedRule.inbound_tags,
            SpeedLevel.down_mbps,
            SpeedLevel.up_mbps,
        )
        .join(SpeedLevel, SpeedLevel.id == SpeedRule.level_id)
        .order_by(SpeedRule.id)
    )
    if for_update:
        statement = statement.with_for_update()
    rows = (await db.execute(statement)).all()
    if not rows:
        return {}
    chosen: dict[int, set[int]] = defaultdict(set)
    limited = [rule_id for rule_id, _, _, nodes_limited, _, _, _ in rows if nodes_limited]
    if limited:
        node_rows = select(speed_rule_nodes.c.rule_id, speed_rule_nodes.c.node_id).where(
            speed_rule_nodes.c.rule_id.in_(limited)
        )
        if for_update:
            node_rows = node_rows.with_for_update()
        for rule_id, node_id in (await db.execute(node_rows)).all():
            chosen[rule_id].add(node_id)
    return {
        rule_id: RuleState(
            rule_id,
            down_mbps,
            up_mbps,
            entry_points(tags) if tags is not None else None,
            frozenset(chosen.get(rule_id, ())) if nodes_limited else None,
            bool(enabled) and bool(active),
        )
        for rule_id, enabled, active, nodes_limited, tags, down_mbps, up_mbps in rows
    }


def _personal_users():
    return select(UserSpeedAssignment.user_id)


async def _group_memberships(
    db: AsyncSession, rule_ids: Sequence[int], user_ids: Sequence[int] | None = None
) -> dict[int, tuple[int, set[int]]]:
    found: dict[int, tuple[int, set[int]]] = {}
    if not rule_ids:
        return found
    statement = (
        select(SpeedRuleMember.user_id, UserSpeedGroupCap.cap_revision, SpeedRuleMember.rule_id)
        .join(UserSpeedGroupCap, UserSpeedGroupCap.user_id == SpeedRuleMember.user_id)
        .where(SpeedRuleMember.rule_id.in_(list(rule_ids)), SpeedRuleMember.user_id.not_in(_personal_users()))
        .order_by(SpeedRuleMember.user_id, SpeedRuleMember.rule_id)
    )
    chunks = [None] if user_ids is None else list(chunked(list(user_ids)))
    for chunk in chunks:
        bounded = statement if chunk is None else statement.where(SpeedRuleMember.user_id.in_(chunk))
        for user_id, revision, rule_id in (await db.execute(bounded)).all():
            found.setdefault(user_id, (revision, set()))[1].add(rule_id)
    return found


async def _group_entries(db: AsyncSession, node_id: int, states: Mapping[int, RuleState]) -> list[SpeedEntry]:
    merged = MergeCache(states)
    memberships = await _group_memberships(db, live_covering(states, node_id))
    return [group_entry(user_id, revision, merged(rule_ids)) for user_id, (revision, rule_ids) in memberships.items()]


async def _member_rules(db: AsyncSession, user_id: int, *, for_update: bool = False) -> list[int]:
    statement = (
        select(SpeedRuleMember.rule_id).where(SpeedRuleMember.user_id == user_id).order_by(SpeedRuleMember.rule_id)
    )
    if for_update:
        statement = statement.with_for_update()
    return list((await db.execute(statement)).scalars().all())


def _group_plan(
    user_id: int, revision: int, rule_ids: Iterable[int], states: Mapping[int, RuleState]
) -> tuple[SpeedEntry, dict[int, SpeedEntry]]:
    live = [states[rule_id] for rule_id in rule_ids if rule_id in states and states[rule_id].live]
    merged = MergeCache(states)
    everywhere = [state.rule_id for state in live if state.nodes is None]
    fallback = group_entry(user_id, revision, merged(everywhere))
    chosen = sorted({node_id for state in live if state.nodes is not None for node_id in state.nodes})
    per_node = {
        node_id: group_entry(user_id, revision, merged([state.rule_id for state in live if state.covers(node_id)]))
        for node_id in chosen
    }
    return fallback, per_node


async def group_plan_entries(
    db: AsyncSession,
    user_id: int,
    revision: int,
    states: Mapping[int, RuleState] | None = None,
    *,
    for_update: bool = False,
) -> tuple[SpeedEntry, dict[int, SpeedEntry]]:
    states = await rule_states(db, for_update=for_update) if states is None else states
    return _group_plan(user_id, revision, await _member_rules(db, user_id, for_update=for_update), states)


async def _cap_entries(db: AsyncSession, node_id: int) -> list[SpeedEntry]:
    rows = await db.execute(
        select(
            UserSpeedAssignment.user_id,
            UserSpeedAssignment.cap_revision,
            SpeedLevel.down_mbps,
            SpeedLevel.up_mbps,
            UserSpeedAssignment.inbound_tags,
        )
        .join(SpeedLevel, SpeedLevel.id == UserSpeedAssignment.level_id)
        .where(_in_scope(node_id))
        .order_by(UserSpeedAssignment.user_id)
    )
    personal = [
        cap_entry(user_id, revision, down, up, Scope(None, entry_points(tags)))
        for user_id, revision, down, up, tags in rows.all()
    ]
    states = await rule_states(db)
    if not states:
        return personal
    grouped = await _group_entries(db, node_id, states)
    return sorted([*personal, *grouped], key=user_id_of)


async def speed_snapshot(db: AsyncSession, node_id: int) -> tuple[int, list[SpeedEntry]]:
    snapshot_revision = await read_commit_revision(db)
    return snapshot_revision, await _cap_entries(db, node_id)


async def healing_snapshot(db: AsyncSession, high_water: int, node_id: int) -> tuple[int, list[SpeedEntry]]:
    await lock_commit_counter(db)
    snapshot_revision = max(await read_commit_revision(db), high_water) + 1
    await set_commit_revision(db, snapshot_revision)
    return snapshot_revision, await _cap_entries(db, node_id)


def _due(now: dt):
    return or_(PerNodeCapStatus.next_attempt_at.is_(None), PerNodeCapStatus.next_attempt_at <= now)


async def pending_for_node(db: AsyncSession, node_id: int, now: dt, limit: int) -> list[SpeedEntry]:
    status_join = and_(PerNodeCapStatus.user_id == UserSpeedAssignment.user_id, PerNodeCapStatus.node_id == node_id)
    covered = _in_scope(node_id)
    behind = and_(
        PerNodeCapStatus.confirmed_revision < UserSpeedAssignment.cap_revision,
        or_(PerNodeCapStatus.state != CapState.not_applied, _due(now)),
        not_(
            and_(
                PerNodeCapStatus.state == CapState.not_supported,
                PerNodeCapStatus.revision >= UserSpeedAssignment.cap_revision,
            )
        ),
    )
    caps = await db.execute(
        select(
            UserSpeedAssignment.user_id,
            UserSpeedAssignment.cap_revision,
            SpeedLevel.down_mbps,
            SpeedLevel.up_mbps,
            UserSpeedAssignment.inbound_tags,
            covered.label("covered"),
        )
        .join(SpeedLevel, SpeedLevel.id == UserSpeedAssignment.level_id)
        .outerjoin(PerNodeCapStatus, status_join)
        .where(
            or_(and_(covered, PerNodeCapStatus.user_id.is_(None)), and_(PerNodeCapStatus.user_id.is_not(None), behind))
        )
        .order_by(UserSpeedAssignment.user_id)
        .limit(limit)
    )
    entries = [
        cap_entry(user_id, revision, down, up, Scope(None, entry_points(tags)))
        if in_scope
        else clear_entry(user_id, revision)
        for user_id, revision, down, up, tags, in_scope in caps.all()
    ]
    removals = await db.execute(
        select(PerNodeCapStatus.user_id, PerNodeCapStatus.revision)
        .outerjoin(UserSpeedAssignment, UserSpeedAssignment.user_id == PerNodeCapStatus.user_id)
        .outerjoin(UserSpeedGroupCap, UserSpeedGroupCap.user_id == PerNodeCapStatus.user_id)
        .where(
            PerNodeCapStatus.node_id == node_id,
            UserSpeedAssignment.user_id.is_(None),
            UserSpeedGroupCap.user_id.is_(None),
            PerNodeCapStatus.state != CapState.not_supported,
            _due(now),
        )
        .order_by(PerNodeCapStatus.user_id)
        .limit(limit)
    )
    entries.extend(clear_entry(user_id, revision) for user_id, revision in removals.all())
    entries.extend(await _pending_group(db, node_id, now, limit))
    return entries


async def _pending_group(db: AsyncSession, node_id: int, now: dt, limit: int) -> list[SpeedEntry]:
    states = await rule_states(db)
    covering = live_covering(states, node_id)
    if covering:
        members = select(SpeedRuleMember.user_id).where(SpeedRuleMember.rule_id.in_(covering))
        covered = UserSpeedGroupCap.user_id.in_(members)
    else:
        covered = false()
    status_join = and_(PerNodeCapStatus.user_id == UserSpeedGroupCap.user_id, PerNodeCapStatus.node_id == node_id)
    behind = and_(
        PerNodeCapStatus.confirmed_revision < UserSpeedGroupCap.cap_revision,
        or_(PerNodeCapStatus.state != CapState.not_applied, _due(now)),
        not_(
            and_(
                PerNodeCapStatus.state == CapState.not_supported,
                PerNodeCapStatus.revision >= UserSpeedGroupCap.cap_revision,
            )
        ),
    )
    rows = (
        await db.execute(
            select(UserSpeedGroupCap.user_id, UserSpeedGroupCap.cap_revision, covered.label("covered"))
            .outerjoin(PerNodeCapStatus, status_join)
            .where(
                UserSpeedGroupCap.user_id.not_in(_personal_users()),
                or_(
                    and_(covered, PerNodeCapStatus.user_id.is_(None)),
                    and_(PerNodeCapStatus.user_id.is_not(None), behind),
                ),
            )
            .order_by(UserSpeedGroupCap.user_id)
            .limit(limit)
        )
    ).all()
    if not rows:
        return []
    memberships = await _group_memberships(db, covering, [user_id for user_id, _, in_scope in rows if in_scope])
    merged = MergeCache(states)
    return [
        group_entry(user_id, revision, merged(memberships[user_id][1]) if user_id in memberships else None)
        for user_id, revision, _ in rows
    ]


def _stateless():
    return and_(PerNodeCapStatus.user_id.not_in(_personal_users()), PerNodeCapStatus.user_id.not_in(_group_users()))


def _group_users():
    return select(UserSpeedGroupCap.user_id)


async def forget_covered_removals(
    db: AsyncSession, node_id: int, snapshot_revision: int, listed: Iterable[int], now: dt | None = None
) -> None:
    await db.execute(
        delete(PerNodeCapStatus).where(
            PerNodeCapStatus.node_id == node_id,
            PerNodeCapStatus.revision <= snapshot_revision,
            _stateless(),
        )
    )
    await _confirm_unlisted(db, node_id, snapshot_revision, set(listed), dt.now(UTC) if now is None else now)


async def _confirm_unlisted(db: AsyncSession, node_id: int, snapshot_revision: int, listed: set[int], now: dt) -> None:
    rows = (
        await db.execute(
            select(
                PerNodeCapStatus.user_id,
                PerNodeCapStatus.state,
                PerNodeCapStatus.confirmed_revision,
                PerNodeCapStatus.confirmed_at,
            )
            .where(PerNodeCapStatus.node_id == node_id, not_(_stateless()))
            .order_by(PerNodeCapStatus.user_id)
        )
    ).all()
    unlisted = [row for row in rows if row[0] not in listed]
    if not unlisted:
        return
    wire = await cap_revisions(db, [user_id for user_id, _, _, _ in unlisted])
    stale = [
        user_id
        for user_id, state, confirmed, confirmed_at in unlisted
        if user_id in wire
        and wire[user_id] <= snapshot_revision
        and (state != CapState.applied or (confirmed or 0) < wire[user_id] or not _fresh(confirmed_at, now))
    ]
    highest = func.max if db.get_bind().dialect.name == "sqlite" else func.greatest
    for chunk in chunked(stale):
        await db.execute(
            update(PerNodeCapStatus)
            .where(PerNodeCapStatus.node_id == node_id, PerNodeCapStatus.user_id.in_(chunk))
            .values(
                state=CapState.applied,
                confirmed_revision=highest(PerNodeCapStatus.confirmed_revision, snapshot_revision),
                reason=None,
                attempts=0,
                next_attempt_at=None,
                confirmed_at=now,
            )
        )


def _new_row(node_id: int, outcome: Outcome) -> PerNodeCapStatus:
    return PerNodeCapStatus(
        node_id=node_id, user_id=outcome.user_id, state=CapState.not_applied, revision=outcome.entry.revision
    )


def _accept(row: PerNodeCapStatus, outcome: Outcome, wanted: int, now: dt) -> None:
    confirmed = max(row.confirmed_revision or 0, outcome.confirmed_revision or outcome.entry.revision)
    row.confirmed_revision = confirmed
    row.revision = max(row.revision, outcome.entry.revision)
    if confirmed >= wanted:
        row.state = CapState.applied
        row.reason = None
        row.attempts = 0
        row.next_attempt_at = None
        row.confirmed_at = now
    elif row.state == CapState.applied:
        row.state = CapState.not_applied
        row.reason = None


def _as_utc(moment: dt) -> dt:
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def _fresh(confirmed_at: dt | None, now: dt) -> bool:
    return confirmed_at is not None and abs(now - _as_utc(confirmed_at)) < CONFIRMATION_REFRESH


def _settled(row: PerNodeCapStatus, outcome: Outcome, wanted: int, now: dt) -> bool:
    return (
        row.state == CapState.applied
        and (row.confirmed_revision or 0) >= wanted
        and row.revision >= outcome.entry.revision
        and row.reason is None
        and not row.attempts
        and row.next_attempt_at is None
        and _fresh(row.confirmed_at, now)
    )


def _fail(row: PerNodeCapStatus, outcome: Outcome, now: dt) -> None:
    same = row.revision == outcome.entry.revision and row.state == CapState.not_applied
    row.state = CapState.not_applied
    row.revision = outcome.entry.revision
    row.reason = _clip(outcome.reason)
    if outcome.result == DeliveryResult.rejected:
        row.attempts = (row.attempts if same else 0) + 1
        row.next_attempt_at = now + td(seconds=backoff_seconds(row.attempts))
    else:
        row.next_attempt_at = None


def _unsupported(row: PerNodeCapStatus, outcome: Outcome) -> None:
    row.state = CapState.not_supported
    row.revision = max(row.revision, outcome.entry.revision)
    row.reason = _clip(outcome.reason)
    row.attempts = 0
    row.next_attempt_at = None


async def cap_revisions(db: AsyncSession, user_ids: Sequence[int]) -> dict[int, int]:
    found: dict[int, int] = {}
    for chunk in chunked(list(user_ids)):
        grouped = await db.execute(
            select(UserSpeedGroupCap.user_id, UserSpeedGroupCap.cap_revision).where(
                UserSpeedGroupCap.user_id.in_(chunk)
            )
        )
        found.update(grouped.all())
        personal = await db.execute(
            select(UserSpeedAssignment.user_id, UserSpeedAssignment.cap_revision).where(
                UserSpeedAssignment.user_id.in_(chunk)
            )
        )
        found.update(personal.all())
    return found


async def _alive(db: AsyncSession, node_id: int, user_ids: Sequence[int]) -> set[int]:
    if (await db.execute(select(Node.id).where(Node.id == node_id))).scalar() is None:
        return set()
    alive: set[int] = set()
    for chunk in chunked(list(user_ids)):
        alive.update((await db.execute(select(User.id).where(User.id.in_(chunk)))).scalars().all())
    return alive


async def _status_rows(db: AsyncSession, node_id: int, user_ids: Sequence[int]) -> dict[int, PerNodeCapStatus]:
    rows: dict[int, PerNodeCapStatus] = {}
    for chunk in chunked(list(user_ids)):
        found = await db.execute(
            select(PerNodeCapStatus)
            .where(PerNodeCapStatus.node_id == node_id, PerNodeCapStatus.user_id.in_(chunk))
            .order_by(PerNodeCapStatus.user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        rows.update((row.user_id, row) for row in found.scalars())
    return rows


async def record_outcomes(db: AsyncSession, node_id: int, outcomes: Iterable[Outcome], now: dt) -> None:
    ordered = sorted(outcomes, key=lambda outcome: (outcome.user_id, outcome.entry.revision))
    user_ids = sorted({outcome.user_id for outcome in ordered})
    if not user_ids:
        return
    alive = await _alive(db, node_id, user_ids)
    wanted = await cap_revisions(db, user_ids)
    rows = await _status_rows(db, node_id, user_ids)
    for outcome in ordered:
        if outcome.user_id not in alive:
            continue
        row = rows.get(outcome.user_id)
        cap = wanted.get(outcome.user_id)
        if cap is None:
            await _record_removal(db, rows, node_id, outcome, row, now)
            continue
        if outcome.entry.clears and outcome.entry.revision < cap:
            if outcome.result == DeliveryResult.accepted and row is not None:
                row.confirmed_revision = max(row.confirmed_revision or 0, outcome.entry.revision)
            continue
        if row is None:
            row = rows[outcome.user_id] = _new_row(node_id, outcome)
            db.add(row)
        if outcome.result == DeliveryResult.accepted:
            if not _settled(row, outcome, cap, now):
                _accept(row, outcome, cap, now)
        elif (row.confirmed_revision or 0) >= cap or row.revision > outcome.entry.revision:
            continue
        elif outcome.result == DeliveryResult.unsupported:
            _unsupported(row, outcome)
        else:
            _fail(row, outcome, now)
    await db.flush()


async def _record_removal(
    db: AsyncSession, rows: dict, node_id: int, outcome: Outcome, row: PerNodeCapStatus | None, now: dt
) -> None:
    if not outcome.entry.clears:
        return
    if outcome.result in (DeliveryResult.accepted, DeliveryResult.unsupported):
        if row is not None and row.revision <= outcome.entry.revision:
            await db.delete(row)
            rows.pop(outcome.user_id, None)
        return
    if row is None:
        row = rows[outcome.user_id] = _new_row(node_id, outcome)
        db.add(row)
    elif row.revision > outcome.entry.revision:
        return
    _fail(row, outcome, now)


def _core_name(core_type) -> str:
    return CORE_NAMES.get(core_type, str(getattr(core_type, "value", core_type)))


def _node_view(
    node_id: int,
    name: str,
    node_status,
    row: PerNodeCapStatus | None,
    cap_revision: int,
    primary: CoreReach | None,
    uncapped: list[str],
) -> NodeCapView:
    confirmed_at = row.confirmed_at if row is not None else None
    if primary is not None and primary.type != CoreType.xray:
        reason = MAIN_CORE_CANNOT_CAP.format(name=_core_name(primary.type))
        return NodeCapView(node_id, name, CapState.not_supported, reason, confirmed_at, uncapped)
    if row is not None and row.state == CapState.not_supported:
        return NodeCapView(node_id, name, CapState.not_supported, row.reason, confirmed_at, uncapped)
    if node_status != NodeStatus.connected:
        return NodeCapView(node_id, name, CapState.not_applied, NODE_NOT_CONNECTED, confirmed_at, uncapped)
    if row is not None and (row.confirmed_revision or 0) >= cap_revision:
        return NodeCapView(node_id, name, CapState.applied, None, confirmed_at, uncapped)
    reason = row.reason if row is not None and row.reason else NOT_CONFIRMED
    return NodeCapView(node_id, name, CapState.not_applied, reason, confirmed_at, uncapped)


async def _user_inbound_tags(db: AsyncSession, user_id: int) -> set[str]:
    rows = await db.execute(
        select(ProxyInbound.tag)
        .join(inbounds_groups_association, inbounds_groups_association.c.inbound_id == ProxyInbound.id)
        .join(Group, Group.id == inbounds_groups_association.c.group_id)
        .join(users_groups_association, users_groups_association.c.groups_id == Group.id)
        .where(users_groups_association.c.user_id == user_id, Group.is_disabled.is_(False))
        .distinct()
    )
    return set(rows.scalars().all())


async def _node_cores(db: AsyncSession) -> dict[int, list[int]]:
    extras: dict[int, list[int]] = defaultdict(list)
    association = node_additional_cores_association.c
    for node_id, core_id in (
        await db.execute(select(association.node_id, association.core_config_id).order_by(association.core_config_id))
    ).all():
        extras[node_id].append(core_id)
    return extras


def _uncapped(cores: Sequence[CoreReach], user_tags: set[str]) -> list[str]:
    names = set()
    for core in cores:
        if core.type != CoreType.xray and core.inbounds & user_tags:
            names.add(_core_name(core.type))
        if core.type == CoreType.xray and core.wireguard_inbounds & user_tags:
            names.add(XRAY_WIREGUARD)
    return sorted(names)


def _reach(
    cores: Mapping[int, CoreReach],
    extras: Mapping[int, list[int]],
    user_tags: set[str],
    node_id: int,
    core_config_id: int | None,
) -> tuple[CoreReach | None, list[str]]:
    primary = cores.get(core_config_id or DEFAULT_CORE_ID) or cores.get(DEFAULT_CORE_ID)
    attached = (cores.get(core_id) for core_id in extras.get(node_id, ()))
    on_node = [core for core in (primary, *attached) if core is not None]
    return primary, _uncapped(on_node, user_tags)


async def _all_nodes(db: AsyncSession):
    return (await db.execute(select(Node.id, Node.name, Node.status, Node.core_config_id).order_by(Node.id))).all()


async def _member_rule_rows(db: AsyncSession, user_id: int) -> list[SpeedRule]:
    statement = (
        select(SpeedRule)
        .join(SpeedRuleMember, SpeedRuleMember.rule_id == SpeedRule.id)
        .where(SpeedRuleMember.user_id == user_id)
        .order_by(SpeedRule.id)
    )
    return list((await db.execute(statement)).scalars().all())


def _active_now(rule: SpeedRule, now: dt) -> bool | None:
    try:
        return active_at(rule, now)
    except ZoneUnavailable:
        return None


def _rule_views(rules: Sequence[SpeedRule], now: dt, overridden: bool) -> list[UserRuleView]:
    return [
        UserRuleView(
            rule.id,
            rule.name,
            _active_now(rule, now),
            bool(rule.enabled) and bool(rule.active),
            next_change(rule, now),
            overridden,
        )
        for rule in rules
    ]


def _removal_unconfirmed(row: PerNodeCapStatus | None, revision: int) -> bool:
    return row is not None and row.state != CapState.not_supported and (row.confirmed_revision or 0) < revision


def _uncovered_node_view(node_id: int, name: str, row: PerNodeCapStatus | None, revision: int) -> NodeCapView:
    confirmed_at = row.confirmed_at if row is not None else None
    if row is not None and row.state == CapState.not_supported:
        return NodeCapView(node_id, name, CapState.not_supported, row.reason, confirmed_at)
    if not _removal_unconfirmed(row, revision):
        return NodeCapView(node_id, name, CapState.applied, None, confirmed_at)
    return NodeCapView(node_id, name, CapState.not_applied, row.reason or REMOVAL_PENDING, confirmed_at)


async def _removal_view(
    db: AsyncSession, rows: Mapping[int, PerNodeCapStatus], rules: list[UserRuleView]
) -> UserCapView:
    names = {}
    if rows:
        names = dict((await db.execute(select(Node.id, Node.name).where(Node.id.in_(list(rows))))).all())
    removals = [
        NodeCapView(node_id, names.get(node_id, ""), CapState.not_applied, row.reason or REMOVAL_PENDING, None)
        for node_id, row in sorted(rows.items())
        if row.state != CapState.not_supported
    ]
    return UserCapView(None, None, removals, source=SOURCE_NONE, rules=rules)


async def _personal_view(
    db: AsyncSession,
    assignment: UserSpeedAssignment,
    level: SpeedLevel,
    rows: Mapping[int, PerNodeCapStatus],
    cores: Mapping[int, CoreReach],
    rules: list[UserRuleView],
) -> UserCapView:
    scope = await read_scope(db, assignment)
    user_tags = await _user_inbound_tags(db, assignment.user_id)
    extras = await _node_cores(db)
    cap = EffectiveCap(level.down_mbps, level.up_mbps, scope.inbound_tags)
    views = []
    for node_id, name, node_status, core_config_id in await _all_nodes(db):
        if not scope.covers(node_id):
            continue
        primary, uncapped = _reach(cores, extras, user_tags, node_id, core_config_id)
        seen = _node_view(node_id, name, node_status, rows.get(node_id), assignment.cap_revision, primary, uncapped)
        views.append(replace(seen, effective=cap))
    return UserCapView(level, assignment.cap_revision, views, scope, SOURCE_PERSONAL, rules)


async def _group_view(
    db: AsyncSession,
    user_id: int,
    revision: int,
    member_rules: Sequence[SpeedRule],
    rows: Mapping[int, PerNodeCapStatus],
    cores: Mapping[int, CoreReach],
    rules: list[UserRuleView],
) -> UserCapView:
    states = await rule_states(db)
    mine = [states[rule.id] for rule in member_rules if rule.id in states]
    merged = MergeCache(states)
    user_tags = await _user_inbound_tags(db, user_id)
    extras = await _node_cores(db)
    views = []
    for node_id, name, node_status, core_config_id in await _all_nodes(db):
        row = rows.get(node_id)
        covering = [state for state in mine if state.covers(node_id)]
        if not covering and not _removal_unconfirmed(row, revision):
            continue
        live = [state for state in covering if state.live]
        cap = merged(state.rule_id for state in live) if live else None
        if cap is None:
            views.append(_uncovered_node_view(node_id, name, row, revision))
            continue
        primary, uncapped = _reach(cores, extras, user_tags, node_id, core_config_id)
        seen = _node_view(node_id, name, node_status, row, revision, primary, uncapped)
        views.append(
            replace(
                seen,
                effective=EffectiveCap(cap.down_mbps, cap.up_mbps, cap.inbound_tags),
                from_rules=cap.rule_ids,
                warnings=merge_warnings([state.cap() for state in live], cap),
            )
        )
    return UserCapView(None, revision, views, None, SOURCE_GROUP, rules)


async def user_cap_view(
    db: AsyncSession, user_id: int, cores: Mapping[int, CoreReach], now: dt | None = None
) -> UserCapView:
    now = dt.now(UTC) if now is None else now
    found = (
        await db.execute(
            select(UserSpeedAssignment, SpeedLevel)
            .join(SpeedLevel, SpeedLevel.id == UserSpeedAssignment.level_id)
            .where(UserSpeedAssignment.user_id == user_id)
        )
    ).first()
    rows = {
        row.node_id: row
        for row in (await db.execute(select(PerNodeCapStatus).where(PerNodeCapStatus.user_id == user_id))).scalars()
    }
    member_rules = await _member_rule_rows(db, user_id)
    if found is not None:
        assignment, level = found
        return await _personal_view(db, assignment, level, rows, cores, _rule_views(member_rules, now, True))
    rules = _rule_views(member_rules, now, False)
    revision = (
        await db.execute(select(UserSpeedGroupCap.cap_revision).where(UserSpeedGroupCap.user_id == user_id))
    ).scalar()
    if revision is None:
        return await _removal_view(db, rows, rules)
    return await _group_view(db, user_id, revision, member_rules, rows, cores, rules)
