from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.fork.crud.speed import EVERYWHERE, Scope
from app.fork.models.speed import SpeedLevel
from app.fork.models.speed_rules import FANOUT_ROW_ID, SpeedFanout, SpeedRule
from app.fork.speed_schedule import ALWAYS, DEFAULT_ZONE, EVERY_DAY

FANOUT_USERS = 1000
OVERLAPS = "overlaps"
NO_GROUPS = "no_groups"
NO_MEMBERS = "no_members"
NO_SERVERS = "no_servers"
UNKNOWN_TAGS = "unknown_tags"
PAUSED = "paused"
ZONE_ERROR = "zone_error"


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


async def create_rule(db: AsyncSession, draft: RuleDraft, now: datetime) -> SpeedRule:
    raise NotImplementedError


async def update_rule(db: AsyncSession, rule_id: int, draft: RuleDraft, now: datetime) -> SpeedRule:
    raise NotImplementedError


async def delete_rule(db: AsyncSession, rule_id: int) -> None:
    raise NotImplementedError


async def rule_views(
    db: AsyncSession,
    *,
    now: datetime,
    inbounds: Collection[str],
    allowed_group_ids: Collection[int] | None = None,
    rule_ids: Sequence[int] | None = None,
) -> list[RuleView]:
    raise NotImplementedError


async def absorb_personal(db: AsyncSession, rule_id: int, *, dry_run: bool, now: datetime) -> AbsorbOutcome:
    raise NotImplementedError


async def refresh(now: datetime) -> RefreshSummary:
    raise NotImplementedError
