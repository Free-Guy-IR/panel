from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial

from sqlalchemy import BigInteger, and_, delete, exists, func, insert, literal, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Group, Node, User, users_groups_association
from app.fork.crud import speed as speed_crud
from app.fork.crud.speed import EVERYWHERE, Scope
from app.fork.models.speed import CapState, PerNodeCapStatus, SpeedLevel, UserSpeedAssignment, user_speed_nodes
from app.fork.models.speed_rules import (
    FANOUT_ROW_ID,
    MAX_SPEED_RULES,
    SpeedFanout,
    SpeedRule,
    SpeedRuleMember,
    UserSpeedGroupCap,
    speed_rule_groups,
    speed_rule_nodes,
)
from app.fork.speed_schedule import (
    ALWAYS,
    DEFAULT_ZONE,
    EVERY_DAY,
    WINDOW,
    Schedule,
    ZoneUnavailable,
    active_at,
    load_zone,
    next_change,
    zone_error,
)
from app.utils.logger import get_logger

FANOUT_USERS = 1000
OVERLAPS = "overlaps"
NO_GROUPS = "no_groups"
NO_MEMBERS = "no_members"
NO_SERVERS = "no_servers"
UNKNOWN_TAGS = "unknown_tags"
PAUSED = "paused"
ZONE_ERROR = "zone_error"
BOUNDARY_LOOKBACK = timedelta(days=9)

logger = get_logger("speed-caps")

_members = SpeedRuleMember.__table__
_caps = UserSpeedGroupCap.__table__
_personal = UserSpeedAssignment.__table__
_statuses = PerNodeCapStatus.__table__
_rules = SpeedRule.__table__
_users = User.__table__
_memberships = users_groups_association
_warned_zones: dict[int, tuple[int, str]] = {}


class RuleNameTaken(Exception):
    pass


class TooManyRules(Exception):
    pass


class RuleNotFound(LookupError):
    pass


class RuleLevelGone(LookupError):
    pass


@dataclass(frozen=True)
class RuleDraft:
    name: str
    level_id: int
    group_ids: tuple[int, ...]
    scope: Scope = EVERYWHERE
    schedule_mode: str = ALWAYS
    window_start_minute: int | None = None
    window_end_minute: int | None = None
    days_mask: int = EVERY_DAY
    timezone: str = DEFAULT_ZONE
    enabled: bool = True


@dataclass(frozen=True)
class RuleWarning:
    kind: str
    rule_id: int | None = None
    node_ids: tuple[int, ...] | None = None
    tags: tuple[str, ...] | None = None


@dataclass(frozen=True)
class RuleView:
    rule: SpeedRule
    level: SpeedLevel
    group_ids: tuple[int, ...]
    group_names: dict[int, str]
    node_ids: tuple[int, ...] | None
    active_now: bool | None
    next_change_at: datetime | None
    zone_error: str | None
    members: int
    overridden_by_personal: int
    warnings: tuple[RuleWarning, ...]


@dataclass(frozen=True)
class AbsorbOutcome:
    matching: int
    differing: int
    rule_active_now: bool
    uncapped_until_window_opens: bool
    moved: int


@dataclass(frozen=True)
class RefreshSummary:
    toggled_rule_ids: tuple[int, ...] = ()
    pairs_added: int = 0
    pairs_removed: int = 0
    users_restamped: int = 0
    users_released: int = 0
    revision: int | None = None
    fanned_out: bool = False
    next_boundary: datetime | None = None


@dataclass(frozen=True)
class _RuleClock:
    rule_id: int
    active: bool
    state_revision: int
    schedule: Schedule
    decided_at: datetime | None = None


@dataclass(frozen=True)
class _Settled:
    stamped: dict[int, set[int]]
    released: set[int]


async def read_fanout(db: AsyncSession) -> int:
    value = (await db.execute(select(SpeedFanout.revision).where(SpeedFanout.id == FANOUT_ROW_ID))).scalar()
    return value or 0


async def raise_fanout(db: AsyncSession, revision: int) -> None:
    table = SpeedFanout.__table__
    raised = await db.execute(
        update(table).where(table.c.id == FANOUT_ROW_ID, table.c.revision < revision).values(revision=revision)
    )
    if raised.rowcount:
        return
    if (await db.execute(select(table.c.id).where(table.c.id == FANOUT_ROW_ID))).scalar() is None:
        await db.execute(insert(table).values(id=FANOUT_ROW_ID, revision=revision))


def _stored_tags(scope: Scope) -> list[str] | None:
    return list(speed_crud.entry_points(scope.inbound_tags)) or None


def _scheduled(schedule, now: datetime) -> bool:
    try:
        return active_at(schedule, now)
    except ZoneUnavailable:
        return False


async def _rule_names(db: AsyncSession) -> list[tuple[int, str]]:
    rows = await db.execute(select(SpeedRule.id, SpeedRule.name).order_by(SpeedRule.id).with_for_update())
    return list(rows.all())


def _name_taken(rows: Iterable[tuple[int, str]], name: str, exclude_id: int | None = None) -> bool:
    folded = name.casefold()
    return any(rule_id != exclude_id and stored.casefold() == folded for rule_id, stored in rows)


async def _locked_rule(db: AsyncSession, rule_id: int) -> SpeedRule:
    statement = (
        select(SpeedRule).where(SpeedRule.id == rule_id).with_for_update().execution_options(populate_existing=True)
    )
    rule = (await db.execute(statement)).scalar_one_or_none()
    if rule is None:
        raise RuleNotFound(rule_id)
    return rule


async def _rule_groups(db: AsyncSession, rule_id: int) -> set[int]:
    statement = select(speed_rule_groups.c.group_id).where(speed_rule_groups.c.rule_id == rule_id).with_for_update()
    return set((await db.execute(statement)).scalars().all())


async def _rule_nodes(db: AsyncSession, rule_id: int) -> set[int]:
    statement = select(speed_rule_nodes.c.node_id).where(speed_rule_nodes.c.rule_id == rule_id).with_for_update()
    return set((await db.execute(statement)).scalars().all())


async def _members_of(db: AsyncSession, rule_id: int) -> set[int]:
    statement = select(_members.c.user_id).where(_members.c.rule_id == rule_id).with_for_update()
    return set((await db.execute(statement)).scalars().all())


async def _write_scope(db: AsyncSession, rule_id: int, draft: RuleDraft) -> None:
    group_ids = sorted(set(draft.group_ids))
    if group_ids:
        await db.execute(
            insert(speed_rule_groups), [{"rule_id": rule_id, "group_id": group_id} for group_id in group_ids]
        )
    if draft.scope.nodes:
        await db.execute(
            insert(speed_rule_nodes),
            [{"rule_id": rule_id, "node_id": node_id} for node_id in sorted(draft.scope.nodes)],
        )


async def _clear_scope(db: AsyncSession, rule_id: int) -> None:
    await db.execute(delete(speed_rule_groups).where(speed_rule_groups.c.rule_id == rule_id))
    await db.execute(delete(speed_rule_nodes).where(speed_rule_nodes.c.rule_id == rule_id))


async def _sync_members(db: AsyncSession, rule_id: int, group_ids: Iterable[int]) -> None:
    chosen = sorted(set(group_ids))
    wanted = select(_memberships.c.user_id).where(_memberships.c.groups_id.in_(chosen))
    await db.execute(delete(_members).where(_members.c.rule_id == rule_id, _members.c.user_id.not_in(wanted)))
    missing = (
        select(_memberships.c.user_id, literal(rule_id, BigInteger))
        .where(
            _memberships.c.groups_id.in_(chosen),
            ~exists().where(_members.c.user_id == _memberships.c.user_id, _members.c.rule_id == rule_id),
        )
        .distinct()
    )
    await db.execute(insert(_members).from_select(["user_id", "rule_id"], missing))


async def _member_rules(db: AsyncSession, user_ids: Sequence[int]) -> dict[int, set[int]]:
    found: dict[int, set[int]] = defaultdict(set)
    for chunk in speed_crud.chunked(list(user_ids)):
        rows = await db.execute(
            select(_members.c.user_id, _members.c.rule_id).where(_members.c.user_id.in_(chunk)).with_for_update()
        )
        for user_id, rule_id in rows.all():
            found[user_id].add(rule_id)
    return found


async def _present(db: AsyncSession, column, user_ids: Sequence[int]) -> set[int]:
    found: set[int] = set()
    for chunk in speed_crud.chunked(list(user_ids)):
        rows = await db.execute(select(column).where(column.in_(chunk)).with_for_update())
        found.update(rows.scalars().all())
    return found


async def _owe_removals(db: AsyncSession, user_ids: Iterable[int], revision: int) -> None:
    for chunk in speed_crud.chunked(sorted(user_ids)):
        await db.execute(
            delete(_statuses).where(_statuses.c.user_id.in_(chunk), _statuses.c.state == CapState.not_supported)
        )
        await db.execute(
            update(_statuses)
            .where(_statuses.c.user_id.in_(chunk))
            .values(
                state=CapState.not_applied,
                revision=revision,
                reason=speed_crud.REMOVAL_PENDING,
                attempts=0,
                next_attempt_at=None,
            )
        )


async def _settle(db: AsyncSession, user_ids: Iterable[int], revision: int, now: datetime) -> _Settled:
    ordered = sorted(set(user_ids))
    if not ordered:
        return _Settled({}, set())
    rules_of = await _member_rules(db, ordered)
    capped = await _present(db, _caps.c.user_id, ordered)
    personal = await _present(db, _personal.c.user_id, ordered)
    governed = [user_id for user_id in ordered if user_id not in personal]
    stamped = [user_id for user_id in governed if rules_of.get(user_id)]
    released = [user_id for user_id in governed if not rules_of.get(user_id)]
    for chunk in speed_crud.chunked([user_id for user_id in stamped if user_id in capped]):
        await db.execute(update(_caps).where(_caps.c.user_id.in_(chunk)).values(cap_revision=revision, updated_at=now))
    for chunk in speed_crud.chunked([user_id for user_id in stamped if user_id not in capped]):
        await db.execute(
            insert(_caps),
            [{"user_id": user_id, "cap_revision": revision, "updated_at": now} for user_id in chunk],
        )
    for chunk in speed_crud.chunked(released):
        await db.execute(delete(_caps).where(_caps.c.user_id.in_(chunk)))
    await _owe_removals(db, released, revision)
    return _Settled({user_id: rules_of[user_id] for user_id in stamped}, set(released))


def _same_definition(rule: SpeedRule, groups: set[int], nodes: set[int], draft: RuleDraft) -> bool:
    limited = draft.scope.nodes is not None
    stored_schedule = (
        rule.schedule_mode,
        rule.window_start_minute,
        rule.window_end_minute,
        rule.days_mask,
        rule.timezone,
    )
    drafted_schedule = (
        draft.schedule_mode,
        draft.window_start_minute,
        draft.window_end_minute,
        draft.days_mask,
        draft.timezone,
    )
    return (
        rule.level_id == draft.level_id
        and groups == set(draft.group_ids)
        and bool(rule.nodes_limited) == limited
        and (not limited or nodes == set(draft.scope.nodes))
        and speed_crud.entry_points(rule.inbound_tags) == speed_crud.entry_points(draft.scope.inbound_tags)
        and stored_schedule == drafted_schedule
        and bool(rule.enabled) == bool(draft.enabled)
    )


def _write_definition(rule: SpeedRule, draft: RuleDraft, level_id: int) -> None:
    rule.name = draft.name
    rule.level_id = level_id
    rule.nodes_limited = draft.scope.nodes is not None
    rule.inbound_tags = _stored_tags(draft.scope)
    rule.schedule_mode = draft.schedule_mode
    rule.window_start_minute = draft.window_start_minute
    rule.window_end_minute = draft.window_end_minute
    rule.days_mask = draft.days_mask
    rule.timezone = draft.timezone
    rule.enabled = draft.enabled


async def create_rule(db: AsyncSession, draft: RuleDraft, now: datetime) -> SpeedRule:
    await speed_crud.lock_commit_counter(db)
    names = await _rule_names(db)
    if len(names) >= MAX_SPEED_RULES:
        raise TooManyRules(MAX_SPEED_RULES)
    if _name_taken(names, draft.name):
        raise RuleNameTaken(draft.name)
    level = await speed_crud.get_level(db, draft.level_id, for_update=True)
    if level is None:
        raise RuleLevelGone(draft.level_id)
    revision = await speed_crud.next_commit_revision(db)
    rule = SpeedRule(
        name=draft.name,
        level_id=level.id,
        active=_scheduled(draft, now),
        state_revision=revision,
        nodes_limited=draft.scope.nodes is not None,
        inbound_tags=_stored_tags(draft.scope),
        schedule_mode=draft.schedule_mode,
        window_start_minute=draft.window_start_minute,
        window_end_minute=draft.window_end_minute,
        days_mask=draft.days_mask,
        timezone=draft.timezone,
        enabled=draft.enabled,
        active_changed_at=now,
        created_at=now,
        updated_at=now,
    )
    db.add(rule)
    await db.flush()
    await _write_scope(db, rule.id, draft)
    await _sync_members(db, rule.id, draft.group_ids)
    await _settle(db, await _members_of(db, rule.id), revision, now)
    await raise_fanout(db, revision)
    await db.flush()
    return rule


async def update_rule(db: AsyncSession, rule_id: int, draft: RuleDraft, now: datetime) -> SpeedRule:
    await speed_crud.lock_commit_counter(db)
    rule = await _locked_rule(db, rule_id)
    if _name_taken(await _rule_names(db), draft.name, exclude_id=rule_id):
        raise RuleNameTaken(draft.name)
    if _same_definition(rule, await _rule_groups(db, rule_id), await _rule_nodes(db, rule_id), draft):
        rule.name = draft.name
        rule.updated_at = now
        await db.flush()
        return rule
    level = await speed_crud.get_level(db, draft.level_id, for_update=True)
    if level is None:
        raise RuleLevelGone(draft.level_id)
    revision = await speed_crud.next_commit_revision(db)
    before = await _members_of(db, rule_id)
    active = _scheduled(draft, now)
    if active != bool(rule.active):
        rule.active_changed_at = now
    _write_definition(rule, draft, level.id)
    rule.active = active
    rule.state_revision = revision
    rule.updated_at = now
    await db.flush()
    await _clear_scope(db, rule_id)
    await _write_scope(db, rule_id, draft)
    await _sync_members(db, rule_id, draft.group_ids)
    await _settle(db, before | await _members_of(db, rule_id), revision, now)
    await raise_fanout(db, revision)
    await db.flush()
    return rule


async def delete_rule(db: AsyncSession, rule_id: int) -> None:
    await speed_crud.lock_commit_counter(db)
    rule = await _locked_rule(db, rule_id)
    revision = await speed_crud.next_commit_revision(db)
    members = await _members_of(db, rule_id)
    await db.execute(delete(_members).where(_members.c.rule_id == rule_id))
    await _clear_scope(db, rule_id)
    await db.delete(rule)
    await db.flush()
    await _settle(db, members, revision, datetime.now(UTC))
    await raise_fanout(db, revision)
    await db.flush()


async def _assignments(db: AsyncSession, user_ids: Sequence[int]) -> dict[int, tuple[int, bool, list | None]]:
    found: dict[int, tuple[int, bool, list | None]] = {}
    for chunk in speed_crud.chunked(list(user_ids)):
        rows = await db.execute(
            select(_personal.c.user_id, _personal.c.level_id, _personal.c.nodes_limited, _personal.c.inbound_tags)
            .where(_personal.c.user_id.in_(chunk))
            .with_for_update()
        )
        for user_id, level_id, nodes_limited, tags in rows.all():
            found[user_id] = (level_id, bool(nodes_limited), tags)
    return found


async def _personal_nodes(db: AsyncSession, user_ids: Sequence[int]) -> dict[int, set[int]]:
    found: dict[int, set[int]] = defaultdict(set)
    for chunk in speed_crud.chunked(list(user_ids)):
        rows = await db.execute(
            select(user_speed_nodes.c.user_id, user_speed_nodes.c.node_id)
            .where(user_speed_nodes.c.user_id.in_(chunk))
            .with_for_update()
        )
        for user_id, node_id in rows.all():
            found[user_id].add(node_id)
    return found


async def _live_members(db: AsyncSession, group_ids: Iterable[int]) -> set[int]:
    statement = select(_memberships.c.user_id).where(_memberships.c.groups_id.in_(sorted(group_ids))).distinct()
    return set((await db.execute(statement)).scalars().all())


async def absorb_personal(db: AsyncSession, rule_id: int, *, dry_run: bool, now: datetime) -> AbsorbOutcome:
    await speed_crud.lock_commit_counter(db)
    rule = await _locked_rule(db, rule_id)
    rule_nodes = await _rule_nodes(db, rule_id)
    group_ids = await _rule_groups(db, rule_id)
    stored = await _members_of(db, rule_id)
    if dry_run:
        members = await _live_members(db, group_ids)
    else:
        await _sync_members(db, rule_id, group_ids)
        members = await _members_of(db, rule_id)
    assignments = await _assignments(db, sorted(members))
    chosen = await _personal_nodes(db, sorted(assignments))
    wanted_tags = speed_crud.entry_points(rule.inbound_tags)
    matching = sorted(
        user_id
        for user_id, (level_id, nodes_limited, tags) in assignments.items()
        if level_id == rule.level_id
        and nodes_limited == bool(rule.nodes_limited)
        and (not nodes_limited or chosen.get(user_id, set()) == rule_nodes)
        and speed_crud.entry_points(tags) == wanted_tags
    )
    active_now = _scheduled(rule, now)
    outcome = AbsorbOutcome(len(matching), len(assignments) - len(matching), active_now, not active_now, 0)
    changed = stored ^ members
    if dry_run or not (matching or changed):
        return outcome
    revision = await speed_crud.next_commit_revision(db)
    await _settle(db, changed, revision, now)
    for chunk in speed_crud.chunked(matching):
        await db.execute(delete(user_speed_nodes).where(user_speed_nodes.c.user_id.in_(chunk)))
        await db.execute(delete(_personal).where(_personal.c.user_id.in_(chunk)))
    await _settle(db, matching, revision, now)
    await raise_fanout(db, revision)
    await db.flush()
    return replace(outcome, moved=len(matching))


def _view_tags(tags) -> tuple[str, ...] | None:
    return None if tags is None else speed_crud.entry_points(tags)


def _shared_nodes(mine: frozenset[int] | None, theirs: frozenset[int] | None) -> tuple[bool, tuple[int, ...] | None]:
    if mine is None and theirs is None:
        return True, None
    common = theirs if mine is None else mine if theirs is None else mine & theirs
    return bool(common), tuple(sorted(common))


async def _counts(db: AsyncSession, statement) -> dict[int, int]:
    return {rule_id: count for rule_id, count in (await db.execute(statement)).all()}


async def _partners(db: AsyncSession, rule_ids: Sequence[int]) -> dict[int, set[int]]:
    mine = _members.alias("mine")
    theirs = _members.alias("theirs")
    rows = await db.execute(
        select(mine.c.rule_id, theirs.c.rule_id)
        .join(theirs, and_(theirs.c.user_id == mine.c.user_id, theirs.c.rule_id != mine.c.rule_id))
        .where(mine.c.rule_id.in_(list(rule_ids)))
        .distinct()
    )
    found: dict[int, set[int]] = defaultdict(set)
    for rule_id, other_id in rows.all():
        found[rule_id].add(other_id)
    return found


def _overlaps(rule_id: int, partners: Iterable[int], shape: dict, visible: set[int]) -> list[RuleWarning]:
    found: list[RuleWarning] = []
    caps, tags, nodes = shape[rule_id]
    for other_id in sorted(partners):
        if other_id not in shape:
            continue
        other_caps, other_tags, other_nodes = shape[other_id]
        shared, node_ids = _shared_nodes(nodes, other_nodes)
        if not shared or (caps == other_caps and tags == other_tags):
            continue
        warning = RuleWarning(OVERLAPS, rule_id=other_id if other_id in visible else None, node_ids=node_ids)
        if warning not in found:
            found.append(warning)
    return found


def _rule_warnings(
    rule: SpeedRule, group_ids, members: int, node_ids, inbounds: set[str], zone_problem: str | None
) -> list[RuleWarning]:
    found: list[RuleWarning] = []
    if not group_ids:
        found.append(RuleWarning(NO_GROUPS))
    if not members:
        found.append(RuleWarning(NO_MEMBERS))
    if rule.nodes_limited and not node_ids:
        found.append(RuleWarning(NO_SERVERS))
    unknown = tuple(tag for tag in speed_crud.entry_points(rule.inbound_tags) if tag not in inbounds)
    if unknown:
        found.append(RuleWarning(UNKNOWN_TAGS, tags=unknown))
    if not rule.enabled:
        found.append(RuleWarning(PAUSED))
    if zone_problem is not None:
        found.append(RuleWarning(ZONE_ERROR))
    return found


async def rule_views(
    db: AsyncSession,
    *,
    now: datetime,
    inbounds: Collection[str],
    allowed_group_ids: Collection[int] | None = None,
    rule_ids: Sequence[int] | None = None,
) -> list[RuleView]:
    rows = (
        await db.execute(
            select(SpeedRule, SpeedLevel).join(SpeedLevel, SpeedLevel.id == SpeedRule.level_id).order_by(SpeedRule.id)
        )
    ).all()
    if not rows:
        return []
    groups: dict[int, dict[int, str]] = defaultdict(dict)
    for rule_id, group_id, name in (
        await db.execute(
            select(speed_rule_groups.c.rule_id, Group.id, Group.name)
            .join(Group, Group.id == speed_rule_groups.c.group_id)
            .order_by(speed_rule_groups.c.rule_id, Group.id)
        )
    ).all():
        groups[rule_id][group_id] = name
    nodes: dict[int, set[int]] = defaultdict(set)
    for rule_id, node_id in (
        await db.execute(
            select(speed_rule_nodes.c.rule_id, speed_rule_nodes.c.node_id).join(
                Node, Node.id == speed_rule_nodes.c.node_id
            )
        )
    ).all():
        nodes[rule_id].add(node_id)
    allowed = None if allowed_group_ids is None else set(allowed_group_ids)
    visible = {
        rule.id for rule, _level in rows if allowed is None or (groups[rule.id] and set(groups[rule.id]) <= allowed)
    }
    wanted = None if rule_ids is None else set(rule_ids)
    chosen = [(rule, level) for rule, level in rows if rule.id in visible and (wanted is None or rule.id in wanted)]
    if not chosen:
        return []
    ids = [rule.id for rule, _level in chosen]
    members = await _counts(
        db, select(_members.c.rule_id, func.count()).where(_members.c.rule_id.in_(ids)).group_by(_members.c.rule_id)
    )
    overridden = await _counts(
        db,
        select(_members.c.rule_id, func.count())
        .join(_personal, _personal.c.user_id == _members.c.user_id)
        .where(_members.c.rule_id.in_(ids))
        .group_by(_members.c.rule_id),
    )
    partners = await _partners(db, ids)
    shape = {
        rule.id: (
            (level.down_mbps, level.up_mbps),
            _view_tags(rule.inbound_tags),
            frozenset(nodes[rule.id]) if rule.nodes_limited else None,
        )
        for rule, level in rows
    }
    known = set(inbounds)
    views = []
    for rule, level in chosen:
        node_ids = tuple(sorted(nodes[rule.id])) if rule.nodes_limited else None
        try:
            active_now = active_at(rule, now)
        except ZoneUnavailable:
            active_now = None
        zone_problem = zone_error(rule) if rule.schedule_mode == WINDOW else None
        warnings = _rule_warnings(
            rule, groups[rule.id], members.get(rule.id, 0), node_ids, known, zone_problem
        ) + _overlaps(rule.id, partners.get(rule.id, ()), shape, visible)
        views.append(
            RuleView(
                rule=rule,
                level=level,
                group_ids=tuple(groups[rule.id]),
                group_names=dict(groups[rule.id]),
                node_ids=node_ids,
                active_now=active_now,
                next_change_at=next_change(rule, now),
                zone_error=zone_problem,
                members=members.get(rule.id, 0),
                overridden_by_personal=overridden.get(rule.id, 0),
                warnings=tuple(warnings),
            )
        )
    return views


def _as_utc(instant: datetime) -> datetime:
    return instant.replace(tzinfo=UTC) if instant.tzinfo is None else instant.astimezone(UTC)


def _latest(*instants: datetime | None) -> datetime | None:
    return max((_as_utc(instant) for instant in instants if instant is not None), default=None)


async def _rule_clocks(db: AsyncSession, *, for_update: bool = False) -> list[_RuleClock]:
    statement = select(
        _rules.c.id,
        _rules.c.active,
        _rules.c.state_revision,
        _rules.c.schedule_mode,
        _rules.c.window_start_minute,
        _rules.c.window_end_minute,
        _rules.c.days_mask,
        _rules.c.timezone,
        _rules.c.enabled,
        _rules.c.updated_at,
        _rules.c.active_changed_at,
    ).order_by(_rules.c.id)
    if for_update:
        statement = statement.with_for_update()
    return [
        _RuleClock(
            rule_id,
            bool(active),
            state_revision,
            Schedule(mode, start, end, days, zone, bool(enabled)),
            _latest(updated_at, active_changed_at),
        )
        for rule_id, active, state_revision, mode, start, end, days, zone, enabled, updated_at, active_changed_at in (
            await db.execute(statement)
        ).all()
    ]


def _warn_zone(clock: _RuleClock) -> None:
    key = (clock.state_revision, clock.schedule.timezone)
    if _warned_zones.get(clock.rule_id) == key:
        return
    _warned_zones[clock.rule_id] = key
    logger.warning(
        f"speed rule {clock.rule_id} keeps its stored state because its time zone "
        f"{clock.schedule.timezone!r} cannot be loaded"
    )


def _due_toggles(clocks: Iterable[_RuleClock], now: datetime, *, warn: bool) -> dict[int, bool]:
    moment = _as_utc(now)
    due: dict[int, bool] = {}
    for clock in clocks:
        if not clock.schedule.enabled:
            continue
        try:
            wanted = active_at(clock.schedule, now)
        except ZoneUnavailable:
            if warn:
                _warn_zone(clock)
            continue
        if warn:
            _warned_zones.pop(clock.rule_id, None)
        if clock.decided_at is not None and clock.decided_at > moment:
            continue
        if wanted != clock.active:
            due[clock.rule_id] = wanted
    return due


def _next_boundary(clocks: Iterable[_RuleClock], now: datetime) -> datetime | None:
    changes = [next_change(clock.schedule, now) for clock in clocks]
    return min((change for change in changes if change is not None), default=None)


def _wanted_pair(user_column, rule_column):
    return (
        select(speed_rule_groups.c.rule_id)
        .select_from(
            speed_rule_groups.join(_memberships, _memberships.c.groups_id == speed_rule_groups.c.group_id).join(
                _users, _users.c.id == _memberships.c.user_id
            )
        )
        .where(speed_rule_groups.c.rule_id == rule_column, _memberships.c.user_id == user_column)
        .exists()
    )


def _missing_pairs():
    return (
        select(_memberships.c.user_id, speed_rule_groups.c.rule_id)
        .select_from(
            speed_rule_groups.join(_memberships, _memberships.c.groups_id == speed_rule_groups.c.group_id).join(
                _users, _users.c.id == _memberships.c.user_id
            )
        )
        .where(
            ~exists().where(
                _members.c.user_id == _memberships.c.user_id, _members.c.rule_id == speed_rule_groups.c.rule_id
            )
        )
    )


def _stale_pairs():
    return select(_members.c.user_id, _members.c.rule_id).where(~_wanted_pair(_members.c.user_id, _members.c.rule_id))


async def _membership_drifted(db: AsyncSession) -> bool:
    if (await db.execute(_missing_pairs().limit(1))).first() is not None:
        return True
    return (await db.execute(_stale_pairs().limit(1))).first() is not None


async def _drop_pairs(db: AsyncSession, pairs: Sequence[tuple[int, int]]) -> None:
    by_rule: dict[int, list[int]] = defaultdict(list)
    for user_id, rule_id in pairs:
        by_rule[rule_id].append(user_id)
    for rule_id, user_ids in sorted(by_rule.items()):
        for chunk in speed_crud.chunked(sorted(user_ids)):
            await db.execute(delete(_members).where(_members.c.rule_id == rule_id, _members.c.user_id.in_(chunk)))


async def _add_pairs(db: AsyncSession, pairs: Sequence[tuple[int, int]]) -> None:
    for chunk in speed_crud.chunked(list(pairs)):
        await db.execute(insert(_members), [{"user_id": user_id, "rule_id": rule_id} for user_id, rule_id in chunk])


async def _apply_toggles(db: AsyncSession, due: dict[int, bool], revision: int, now: datetime) -> int:
    for wanted in (True, False):
        rule_ids = sorted(rule_id for rule_id, active in due.items() if active is wanted)
        if rule_ids:
            await db.execute(
                update(_rules)
                .where(_rules.c.id.in_(rule_ids))
                .values(active=wanted, state_revision=revision, active_changed_at=now)
            )
    toggled_members = select(_members.c.user_id).where(_members.c.rule_id.in_(sorted(due)))
    restamped = await db.execute(
        update(_caps).where(_caps.c.user_id.in_(toggled_members)).values(cap_revision=revision, updated_at=now)
    )
    return restamped.rowcount or 0


def _last_boundary(schedule: Schedule, now: datetime) -> datetime | None:
    if schedule.schedule_mode != WINDOW or load_zone(schedule.timezone) is None:
        return None
    last = None
    probe = next_change(schedule, now - BOUNDARY_LOOKBACK)
    while probe is not None and probe <= now:
        last = probe
        probe = next_change(schedule, probe)
    return last


def _boundary_text(schedule: Schedule, now: datetime) -> str:
    instant = _last_boundary(schedule, now)
    if instant is None:
        return f"with no window boundary ({schedule.schedule_mode})"
    local = instant.astimezone(load_zone(schedule.timezone))
    return f"at {instant.astimezone(UTC).isoformat()} ({local.isoformat()} {schedule.timezone})"


def _log_refresh(
    summary: RefreshSummary,
    clocks: Sequence[_RuleClock],
    due: dict[int, bool],
    settled: _Settled,
    restamped_by_toggles: int,
    now: datetime,
) -> None:
    if due:
        by_id = {clock.rule_id: clock for clock in clocks}
        switched = "; ".join(
            f"rule {rule_id} {'on' if due[rule_id] else 'off'} {_boundary_text(by_id[rule_id].schedule, now)}"
            for rule_id in sorted(due)
        )
        logger.info(
            f"speed rules switched at revision {summary.revision}: {switched}; "
            f"{restamped_by_toggles} members restamped, fan-out raised to {summary.revision}"
        )
    if summary.pairs_added or summary.pairs_removed:
        logger.info(
            f"speed rule membership changed at revision {summary.revision}: {summary.pairs_added} pairs added, "
            f"{summary.pairs_removed} removed, {len(settled.stamped)} users stamped, {len(settled.released)} "
            f"released; fan-out {'raised' if summary.fanned_out else 'not raised'}"
        )


async def _refresh_locked(db: AsyncSession, now: datetime) -> RefreshSummary:
    await speed_crud.lock_commit_counter(db)
    clocks = await _rule_clocks(db, for_update=True)
    due = _due_toggles(clocks, now, warn=False)
    added = sorted({(user_id, rule_id) for user_id, rule_id in (await db.execute(_missing_pairs().distinct())).all()})
    removed = sorted(
        {(user_id, rule_id) for user_id, rule_id in (await db.execute(_stale_pairs().with_for_update())).all()}
    )
    if not due and not added and not removed:
        return RefreshSummary()
    revision = await speed_crud.next_commit_revision(db)
    await _drop_pairs(db, removed)
    await _add_pairs(db, added)
    settled = await _settle(db, {user_id for user_id, _rule_id in (*added, *removed)}, revision, now)
    restamped_by_toggles = await _apply_toggles(db, due, revision, now) if due else 0
    untouched_by_toggles = [user_id for user_id, rule_ids in settled.stamped.items() if not rule_ids & due.keys()]
    fanned_out = bool(due) or len(settled.stamped) + len(settled.released) > FANOUT_USERS
    if fanned_out:
        await raise_fanout(db, revision)
    summary = RefreshSummary(
        toggled_rule_ids=tuple(sorted(due)),
        pairs_added=len(added),
        pairs_removed=len(removed),
        users_restamped=restamped_by_toggles + len(untouched_by_toggles),
        users_released=len(settled.released),
        revision=revision,
        fanned_out=fanned_out,
    )
    _log_refresh(summary, clocks, due, settled, restamped_by_toggles, now)
    return summary


async def _apply_refresh(conn, *, now: datetime) -> RefreshSummary:
    if conn.dialect.name == "sqlite":
        await conn.execute(text("BEGIN IMMEDIATE"))
    db = AsyncSession(bind=conn, expire_on_commit=False)
    try:
        summary = await _refresh_locked(db, now)
        await db.flush()
        return summary
    finally:
        await db.close()


async def refresh(now: datetime) -> RefreshSummary:
    from app.fork.operation import speed_push
    from app.jobs.record_usages import run_in_retried_transaction

    async with speed_push._state.database, speed_push.GetDB() as db:
        clocks = await _rule_clocks(db)
        due = _due_toggles(clocks, now, warn=True)
        drifted = await _membership_drifted(db)
    boundary = _next_boundary(clocks, now)
    if not due and not drifted:
        return RefreshSummary(next_boundary=boundary)
    async with speed_push._state.database:
        summary = await run_in_retried_transaction(partial(_apply_refresh, now=now))
    return replace(summary, next_boundary=boundary)
