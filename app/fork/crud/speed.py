import time
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime as dt, timedelta as td
from enum import StrEnum

from sqlalchemy import and_, delete, func, insert, not_, or_, select, update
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
from app.fork.speed_wire import SpeedEntry, mbps_to_bps, speed_email

BACKOFF_BASE_SECONDS = 30
BACKOFF_MAX_SECONDS = 3600
REMOVAL_PENDING = "the cap removal has not reached this node yet"
NOT_CONFIRMED = "the node has not confirmed this cap yet"
NODE_NOT_CONNECTED = "the node is not connected"
MAIN_CORE_CANNOT_CAP = "the node's main core is {name}, which cannot enforce speed caps"
DEFAULT_CORE_ID = 1
CORE_NAMES = {
    CoreType.singbox: "sing-box",
    CoreType.wg: "wireguard",
    CoreType.openvpn: "openvpn",
    CoreType.l2tp: "l2tp",
    CoreType.mtproto: "mtproto",
}
XRAY_WIREGUARD = "wireguard (xray)"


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
class NodeCapView:
    node_id: int
    node_name: str
    state: CapState
    reason: str | None
    confirmed_at: dt | None
    uncapped_backends: list[str] = field(default_factory=list)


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


def backoff_seconds(attempts: int) -> int:
    return min(BACKOFF_BASE_SECONDS * 2 ** max(attempts - 1, 0), BACKOFF_MAX_SECONDS)


def _clip(reason: str | None) -> str | None:
    return None if reason is None else reason[:REASON_LENGTH]


def _counter_filter():
    return SpeedCommitCounter.__table__.c.id == COUNTER_ROW_ID


async def read_commit_revision(db: AsyncSession) -> int:
    value = (await db.execute(select(SpeedCommitCounter.value).where(_counter_filter()))).scalar()
    return value or 0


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


async def levels_with_counts(db: AsyncSession) -> list[tuple[SpeedLevel, int]]:
    counts = (
        select(UserSpeedAssignment.level_id, func.count().label("users"))
        .group_by(UserSpeedAssignment.level_id)
        .subquery()
    )
    rows = await db.execute(
        select(SpeedLevel, func.coalesce(counts.c.users, 0))
        .outerjoin(counts, counts.c.level_id == SpeedLevel.id)
        .order_by(SpeedLevel.down_mbps, SpeedLevel.id)
    )
    return [(level, users) for level, users in rows.all()]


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


async def assign_level(
    db: AsyncSession, user_id: int, level: SpeedLevel | None, scope: Scope = EVERYWHERE
) -> list[SpeedEntry]:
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
    revision = await next_commit_revision(db)
    if wanted is None:
        await db.execute(delete(user_speed_nodes).where(user_speed_nodes.c.user_id == user_id))
        await db.delete(row)
        await db.flush()
        await _owe_removal(db, user_id, revision)
        return [clear_entry(user_id, revision)]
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
    return [cap_entry(user_id, revision, wanted.down_mbps, wanted.up_mbps, scope)]


async def restamp_level(db: AsyncSession, level: SpeedLevel) -> list[SpeedEntry]:
    table = UserSpeedAssignment.__table__
    rows = (
        await db.execute(
            select(table.c.user_id, table.c.nodes_limited, table.c.inbound_tags)
            .where(table.c.level_id == level.id)
            .order_by(table.c.user_id)
            .with_for_update()
        )
    ).all()
    if not rows:
        return []
    revision = await next_commit_revision(db)
    await db.execute(update(table).where(table.c.level_id == level.id).values(cap_revision=revision))
    nodes = await _scope_nodes(db, [user_id for user_id, _, _ in rows], for_update=True)
    return [
        cap_entry(
            user_id,
            revision,
            level.down_mbps,
            level.up_mbps,
            _scope_of(nodes_limited, inbound_tags, nodes.get(user_id, set())),
        )
        for user_id, nodes_limited, inbound_tags in rows
    ]


def _in_scope(node_id: int):
    chosen = select(user_speed_nodes.c.user_id).where(user_speed_nodes.c.node_id == node_id)
    return or_(UserSpeedAssignment.nodes_limited.is_(False), UserSpeedAssignment.user_id.in_(chosen))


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
    return [
        cap_entry(user_id, revision, down, up, Scope(None, entry_points(tags)))
        for user_id, revision, down, up, tags in rows.all()
    ]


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
        .where(
            PerNodeCapStatus.node_id == node_id,
            UserSpeedAssignment.user_id.is_(None),
            PerNodeCapStatus.state != CapState.not_supported,
            _due(now),
        )
        .order_by(PerNodeCapStatus.user_id)
        .limit(limit)
    )
    entries.extend(clear_entry(user_id, revision) for user_id, revision in removals.all())
    return entries


async def forget_covered_removals(db: AsyncSession, node_id: int, snapshot_revision: int) -> None:
    capped = select(UserSpeedAssignment.user_id)
    await db.execute(
        delete(PerNodeCapStatus).where(
            PerNodeCapStatus.node_id == node_id,
            PerNodeCapStatus.revision <= snapshot_revision,
            PerNodeCapStatus.user_id.not_in(capped),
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
        rows = await db.execute(
            select(UserSpeedAssignment.user_id, UserSpeedAssignment.cap_revision).where(
                UserSpeedAssignment.user_id.in_(chunk)
            )
        )
        found.update(rows.all())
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


async def user_cap_view(db: AsyncSession, user_id: int, cores: Mapping[int, CoreReach]) -> UserCapView:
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
    if found is None:
        names = {}
        if rows:
            names = dict((await db.execute(select(Node.id, Node.name).where(Node.id.in_(list(rows))))).all())
        removals = [
            NodeCapView(node_id, names.get(node_id, ""), CapState.not_applied, row.reason or REMOVAL_PENDING, None)
            for node_id, row in sorted(rows.items())
            if row.state != CapState.not_supported
        ]
        return UserCapView(None, None, removals)
    assignment, level = found
    scope = await read_scope(db, assignment)
    user_tags = await _user_inbound_tags(db, user_id)
    extras = await _node_cores(db)
    nodes = (await db.execute(select(Node.id, Node.name, Node.status, Node.core_config_id).order_by(Node.id))).all()
    views = []
    for node_id, name, node_status, core_config_id in nodes:
        if not scope.covers(node_id):
            continue
        primary = cores.get(core_config_id or DEFAULT_CORE_ID) or cores.get(DEFAULT_CORE_ID)
        on_node = [core for core in (primary, *(cores.get(core_id) for core_id in extras[node_id])) if core is not None]
        views.append(
            _node_view(
                node_id,
                name,
                node_status,
                rows.get(node_id),
                assignment.cap_revision,
                primary,
                _uncapped(on_node, user_tags),
            )
        )
    return UserCapView(level, assignment.cap_revision, views, scope)
