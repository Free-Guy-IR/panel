import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Sequence
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.manager import core_manager
from app.db import AsyncSession, get_db
from app.db.base import begin_immediate_if_sqlite
from app.db.models import Group, Node
from app.fork.crud import speed as speed_crud, speed_rules as rules_crud
from app.fork.models.speed_rules import MAX_SPEED_RULES, SpeedRule, speed_rule_groups, speed_rule_nodes
from app.fork.operation import speed_push
from app.fork.routers.speed import NODE_PICKER_SCOPES, _may, _refuse, as_utc
from app.fork.speed_rule_schemas import (
    AbsorbRequest,
    AbsorbResult,
    RuleGroupResponse,
    RuleLevelResponse,
    RuleListResponse,
    RulePayload,
    RuleResponse,
    RuleScheduleResponse,
    RuleWarningResponse,
)
from app.fork.speed_schedule import describe, load_zone
from app.fork.speed_schemas import SpeedScopeResponse
from app.jobs.record_usages import _is_retriable_db_error
from app.models.admin import AdminDetails
from app.operation.permissions import get_allowed_group_ids, is_scope_all
from app.routers.authentication import get_current, require_permission
from app.utils import responses
from app.utils.logger import get_logger

router = APIRouter(tags=["Speed Rules"], prefix="/api/fork", responses={401: responses._401})
logger = get_logger("speed-rules-api")

type ScopeShape = tuple[frozenset[int] | None, tuple[str, ...] | None]

LIST_SCOPES = (("nodes", "read"), ("users", "read"))
GROUP_READ_SCOPES = (("groups", "read_simple"), ("groups", "read"))
RULE_NOT_FOUND = "Speed rule not found"
LEVEL_NOT_FOUND = "Speed level not found"
GROUP_NOT_FOUND = "Group not found"
NODE_NOT_FOUND = "Node not found"
UNKNOWN_INBOUND_TAG = "Unknown inbound tag"
NAME_TAKEN = "A speed rule with this name already exists"
TOO_MANY_RULES = f"At most {MAX_SPEED_RULES} speed rules can exist"
LEVEL_REMOVED = "The speed level was removed while the rule was being saved"
LIST_DENIED = "Permission denied: listing speed rules needs nodes.read or users.read"
GROUPS_DENIED = "Permission denied: choosing groups for a speed rule needs groups.read_simple or groups.read"
GROUP_OUTSIDE_ACCESS = "Permission denied: a speed rule may only name groups this admin may manage"
NODE_SCOPE_DENIED = "Permission denied: limiting a speed rule to chosen nodes needs nodes.read_simple or nodes.read"
TAG_SCOPE_DENIED = "Permission denied: limiting a speed rule to chosen entry points needs hosts.read"
ABSORB_DENIED = "Permission denied: moving personal levels onto a rule needs users.update for all users"
DATABASE_BUSY = "The database was busy; try again"
WRITE_ATTEMPTS = 3
RETRY_PAUSE_SECONDS = 0.05
UNSCOPED: ScopeShape = (None, None)


def panel_clock() -> datetime:
    return datetime.now(UTC)


def _may_any(admin: AdminDetails, scopes) -> bool:
    return any(_may(admin, resource, action) for resource, action in scopes)


async def may_list_rules(admin: AdminDetails = Depends(get_current)) -> AdminDetails:
    if not _may_any(admin, LIST_SCOPES):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=LIST_DENIED)
    return admin


async def may_write_rules(admin: AdminDetails = Depends(require_permission("nodes", "update"))) -> AdminDetails:
    if not _may_any(admin, GROUP_READ_SCOPES):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=GROUPS_DENIED)
    return admin


def _asked_scope(payload: RulePayload) -> ScopeShape:
    scope = payload.scope
    if scope is None:
        return UNSCOPED
    nodes = frozenset(scope.node_ids) if scope.node_ids is not None else None
    tags = speed_crud.entry_points(scope.inbound_tags) if scope.inbound_tags is not None else None
    return nodes, tags


def _scope_refusal(asked: ScopeShape, stored: ScopeShape, admin: AdminDetails) -> str | None:
    if asked[0] != stored[0] and not _may_any(admin, NODE_PICKER_SCOPES):
        return NODE_SCOPE_DENIED
    if asked[1] != stored[1] and not _may(admin, "hosts", "read"):
        return TAG_SCOPE_DENIED
    return None


def _group_refusal(payload: RulePayload, admin: AdminDetails) -> str | None:
    allowed = get_allowed_group_ids(admin)
    if allowed is not None and not set(payload.group_ids) <= set(allowed):
        return GROUP_OUTSIDE_ACCESS
    return None


def _absorb_refusal(admin: AdminDetails) -> str | None:
    if not _may(admin, "users", "update") or not is_scope_all(admin, "users", "update"):
        return ABSORB_DENIED
    if get_allowed_group_ids(admin) is not None:
        return ABSORB_DENIED
    return None


async def _lock(db: AsyncSession) -> None:
    if db.in_transaction():
        await db.rollback()
    await begin_immediate_if_sqlite(db)
    await speed_crud.lock_commit_counter(db)


async def _missing(db: AsyncSession, model, ids: Collection[int]) -> list[int]:
    wanted = sorted(set(ids))
    found: set[int] = set()
    for chunk in speed_crud.chunked(wanted):
        found.update((await db.execute(select(model.id).where(model.id.in_(chunk)))).scalars().all())
    return [item for item in wanted if item not in found]


def _listing(ids: Sequence[int]) -> str:
    return ", ".join(map(str, ids))


async def _visible_rule_ids(
    db: AsyncSession, allowed: Collection[int] | None, rule_ids: Sequence[int] | None = None
) -> set[int]:
    statement = select(SpeedRule.id)
    if rule_ids is not None:
        statement = statement.where(SpeedRule.id.in_(list(rule_ids)))
    existing = set((await db.execute(statement)).scalars().all())
    if allowed is None or not existing:
        return existing
    groups: dict[int, set[int]] = defaultdict(set)
    rows = await db.execute(
        select(speed_rule_groups.c.rule_id, speed_rule_groups.c.group_id)
        .join(Group, Group.id == speed_rule_groups.c.group_id)
        .where(speed_rule_groups.c.rule_id.in_(sorted(existing)))
    )
    for rule_id, group_id in rows.all():
        groups[rule_id].add(group_id)
    permitted = set(allowed)
    return {rule_id for rule_id in existing if groups.get(rule_id) and groups[rule_id] <= permitted}


async def _require_visible(db: AsyncSession, rule_id: int, admin: AdminDetails) -> None:
    if rule_id not in await _visible_rule_ids(db, get_allowed_group_ids(admin), [rule_id]):
        await _refuse(db, status.HTTP_404_NOT_FOUND, RULE_NOT_FOUND)


async def _stored_scope(db: AsyncSession, rule_id: int) -> ScopeShape:
    row = (
        await db.execute(
            select(SpeedRule.nodes_limited, SpeedRule.inbound_tags).where(SpeedRule.id == rule_id).with_for_update()
        )
    ).one_or_none()
    if row is None:
        await _refuse(db, status.HTTP_404_NOT_FOUND, RULE_NOT_FOUND)
    nodes_limited, tags = row
    nodes = None
    if nodes_limited:
        chosen = await db.execute(
            select(speed_rule_nodes.c.node_id)
            .join(Node, Node.id == speed_rule_nodes.c.node_id)
            .where(speed_rule_nodes.c.rule_id == rule_id)
        )
        nodes = frozenset(chosen.scalars().all())
    return nodes, speed_crud.entry_points(tags) if tags is not None else None


async def _scope(db: AsyncSession, asked: ScopeShape, stored: ScopeShape) -> speed_crud.Scope:
    nodes, tags = asked
    added_nodes = sorted(nodes - (stored[0] or frozenset())) if nodes is not None else []
    if added_nodes:
        missing = await _missing(db, Node, added_nodes)
        if missing:
            await _refuse(db, status.HTTP_404_NOT_FOUND, f"{NODE_NOT_FOUND}: {_listing(missing)}")
    kept_tags = set(stored[1] or ())
    added_tags = [tag for tag in tags or () if tag not in kept_tags]
    if added_tags:
        known = set(await core_manager.get_inbounds())
        unknown = [tag for tag in added_tags if tag not in known]
        if unknown:
            await _refuse(db, status.HTTP_400_BAD_REQUEST, f"{UNKNOWN_INBOUND_TAG}: {', '.join(unknown)}")
    return speed_crud.Scope(nodes, tags or ())


async def _draft(db: AsyncSession, payload: RulePayload, stored: ScopeShape) -> rules_crud.RuleDraft:
    if await speed_crud.get_level(db, payload.level_id) is None:
        await _refuse(db, status.HTTP_404_NOT_FOUND, LEVEL_NOT_FOUND)
    missing = await _missing(db, Group, payload.group_ids)
    if missing:
        await _refuse(db, status.HTTP_404_NOT_FOUND, f"{GROUP_NOT_FOUND}: {_listing(missing)}")
    scope = await _scope(db, _asked_scope(payload), stored)
    schedule = payload.schedule.schedule()
    return rules_crud.RuleDraft(
        name=payload.name,
        level_id=payload.level_id,
        group_ids=tuple(sorted(payload.group_ids)),
        scope=scope,
        schedule_mode=schedule.schedule_mode,
        window_start_minute=schedule.window_start_minute,
        window_end_minute=schedule.window_end_minute,
        days_mask=schedule.days_mask,
        timezone=schedule.timezone,
        enabled=payload.enabled,
    )


async def _conflict(db: AsyncSession, payload: RulePayload) -> None:
    await db.rollback()
    missing = await _missing(db, Group, payload.group_ids)
    if missing:
        await _refuse(db, status.HTTP_404_NOT_FOUND, f"{GROUP_NOT_FOUND}: {_listing(missing)}")
    if payload.scope is not None and payload.scope.node_ids is not None:
        missing = await _missing(db, Node, payload.scope.node_ids)
        if missing:
            await _refuse(db, status.HTTP_404_NOT_FOUND, f"{NODE_NOT_FOUND}: {_listing(missing)}")
    if await speed_crud.get_level(db, payload.level_id) is None:
        await _refuse(db, status.HTTP_409_CONFLICT, LEVEL_REMOVED)
    await _refuse(db, status.HTTP_409_CONFLICT, NAME_TAKEN)


async def _save(db: AsyncSession, payload: RulePayload, write: Callable[[], Awaitable[SpeedRule]]) -> int:
    try:
        rule = await write()
        rule_id = rule.id
        await db.commit()
    except rules_crud.RuleNotFound:
        await _refuse(db, status.HTTP_404_NOT_FOUND, RULE_NOT_FOUND)
    except rules_crud.RuleNameTaken:
        await _refuse(db, status.HTTP_409_CONFLICT, NAME_TAKEN)
    except rules_crud.TooManyRules:
        await _refuse(db, status.HTTP_409_CONFLICT, TOO_MANY_RULES)
    except rules_crud.RuleLevelGone:
        await _refuse(db, status.HTTP_409_CONFLICT, LEVEL_REMOVED)
    except IntegrityError:
        await _conflict(db, payload)
    speed_push.nudge_reconcile()
    return rule_id


def _fault(error: DBAPIError) -> str:
    return type(getattr(error, "orig", None) or error).__name__


async def _retried[T](db: AsyncSession, operation: Callable[[], Awaitable[T]]) -> T:
    for attempt in range(1, WRITE_ATTEMPTS + 1):
        try:
            return await operation()
        except DBAPIError as error:
            if not _is_retriable_db_error(error):
                raise
            await db.rollback()
            if attempt == WRITE_ATTEMPTS:
                logger.warning(f"a speed rule write gave up after {attempt} database conflicts ({_fault(error)})")
                break
            logger.warning(f"a speed rule write is redone after database conflict {attempt} ({_fault(error)})")
            await asyncio.sleep(RETRY_PAUSE_SECONDS * attempt)
    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=DATABASE_BUSY)


def _warning(warning: rules_crud.RuleWarning, visible: Collection[int] | None) -> RuleWarningResponse:
    hidden = visible is not None and warning.rule_id is not None and warning.rule_id not in visible
    return RuleWarningResponse(
        kind=warning.kind,
        rule_id=None if hidden else warning.rule_id,
        node_ids=list(warning.node_ids) if warning.node_ids is not None else None,
        tags=list(warning.tags) if warning.tags is not None else None,
    )


def _warnings(view: rules_crud.RuleView, visible: Collection[int] | None) -> list[RuleWarningResponse]:
    shown: list[RuleWarningResponse] = []
    for warning in view.warnings:
        answer = _warning(warning, visible)
        if answer not in shown:
            shown.append(answer)
    return shown


def _rule_scope(view: rules_crud.RuleView) -> SpeedScopeResponse | None:
    nodes = sorted(view.node_ids) if view.node_ids is not None else None
    tags = list(view.rule.inbound_tags or ()) or None
    if nodes is None and tags is None:
        return None
    return SpeedScopeResponse(node_ids=nodes, inbound_tags=tags)


def _rule_response(view: rules_crud.RuleView, names: bool, visible: Collection[int] | None) -> RuleResponse:
    rule = view.rule
    level = view.level
    next_change = as_utc(view.next_change_at)
    zone = load_zone(rule.timezone)
    return RuleResponse(
        id=rule.id,
        name=rule.name,
        level=RuleLevelResponse(id=level.id, name=level.name, down_mbps=level.down_mbps, up_mbps=level.up_mbps),
        groups=[
            RuleGroupResponse(id=group_id, name=view.group_names.get(group_id) if names else None)
            for group_id in view.group_ids
        ],
        scope=_rule_scope(view),
        schedule=RuleScheduleResponse(**describe(rule)),
        enabled=rule.enabled,
        active_now=view.active_now,
        active_applied=rule.active,
        next_change_at=next_change,
        next_change_local=next_change.astimezone(zone) if next_change is not None and zone is not None else None,
        zone_error=view.zone_error,
        members=view.members,
        overridden_by_personal=view.overridden_by_personal,
        warnings=_warnings(view, visible),
        state_revision=rule.state_revision,
        created_at=as_utc(rule.created_at),
        updated_at=as_utc(rule.updated_at),
    )


async def _views(
    db: AsyncSession, now: datetime, allowed: Collection[int] | None, rule_ids: Collection[int] | None
) -> list[rules_crud.RuleView]:
    if rule_ids is not None and not rule_ids:
        return []
    return await rules_crud.rule_views(
        db,
        now=now,
        inbounds=await core_manager.get_inbounds(),
        allowed_group_ids=allowed,
        rule_ids=sorted(rule_ids) if rule_ids is not None else None,
    )


async def _visible_to(db: AsyncSession, admin: AdminDetails) -> set[int] | None:
    allowed = get_allowed_group_ids(admin)
    return None if allowed is None else await _visible_rule_ids(db, allowed)


async def _answer(db: AsyncSession, rule_id: int, now: datetime, admin: AdminDetails) -> RuleResponse:
    visible = await _visible_to(db, admin)
    views = await _views(db, now, None, [rule_id])
    if not views:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=RULE_NOT_FOUND)
    return _rule_response(views[0], _may_any(admin, GROUP_READ_SCOPES), visible)


@router.get("/speed-rules", response_model=RuleListResponse)
async def list_speed_rules(db: AsyncSession = Depends(get_db), admin: AdminDetails = Depends(may_list_rules)):
    now = panel_clock()
    visible = await _visible_to(db, admin)
    views = await _views(db, now, get_allowed_group_ids(admin), visible)
    names = _may_any(admin, GROUP_READ_SCOPES)
    return RuleListResponse(
        rules=[_rule_response(view, names, visible) for view in views], max_rules=MAX_SPEED_RULES, panel_time=now
    )


@router.get("/speed-rules/{rule_id}", response_model=RuleResponse)
async def get_speed_rule(
    rule_id: int, db: AsyncSession = Depends(get_db), admin: AdminDetails = Depends(may_list_rules)
):
    now = panel_clock()
    visible = await _visible_to(db, admin)
    if visible is not None and rule_id not in visible:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=RULE_NOT_FOUND)
    views = await _views(db, now, get_allowed_group_ids(admin), [rule_id])
    if not views:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=RULE_NOT_FOUND)
    return _rule_response(views[0], _may_any(admin, GROUP_READ_SCOPES), visible)


@router.post("/speed-rules", response_model=RuleResponse, status_code=status.HTTP_201_CREATED)
async def create_speed_rule(
    payload: RulePayload, db: AsyncSession = Depends(get_db), admin: AdminDetails = Depends(may_write_rules)
):
    refusal = _scope_refusal(_asked_scope(payload), UNSCOPED, admin) or _group_refusal(payload, admin)
    if refusal is not None:
        await _refuse(db, status.HTTP_403_FORBIDDEN, refusal)
    now = panel_clock()

    async def write() -> int:
        await _lock(db)
        draft = await _draft(db, payload, UNSCOPED)
        return await _save(db, payload, lambda: rules_crud.create_rule(db, draft, now))

    rule_id = await _retried(db, write)
    return await _answer(db, rule_id, now, admin)


@router.put("/speed-rules/{rule_id}", response_model=RuleResponse)
async def edit_speed_rule(
    rule_id: int,
    payload: RulePayload,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(may_write_rules),
):
    refusal = _group_refusal(payload, admin)
    if refusal is not None:
        await _refuse(db, status.HTTP_403_FORBIDDEN, refusal)
    now = panel_clock()
    asked = _asked_scope(payload)

    async def write() -> int:
        await _lock(db)
        await _require_visible(db, rule_id, admin)
        stored = await _stored_scope(db, rule_id)
        scope_refusal = _scope_refusal(asked, stored, admin)
        if scope_refusal is not None:
            await _refuse(db, status.HTTP_403_FORBIDDEN, scope_refusal)
        draft = await _draft(db, payload, stored)
        return await _save(db, payload, lambda: rules_crud.update_rule(db, rule_id, draft, now))

    await _retried(db, write)
    return await _answer(db, rule_id, now, admin)


@router.delete("/speed-rules/{rule_id}")
async def delete_speed_rule(
    rule_id: int, db: AsyncSession = Depends(get_db), admin: AdminDetails = Depends(may_write_rules)
):

    async def write() -> None:
        await _lock(db)
        await _require_visible(db, rule_id, admin)
        try:
            await rules_crud.delete_rule(db, rule_id)
            await db.commit()
        except rules_crud.RuleNotFound:
            await _refuse(db, status.HTTP_404_NOT_FOUND, RULE_NOT_FOUND)

    await _retried(db, write)
    speed_push.nudge_reconcile()
    return {"id": rule_id}


@router.post("/speed-rules/{rule_id}/absorb", response_model=AbsorbResult)
async def absorb_into_speed_rule(
    rule_id: int,
    payload: AbsorbRequest,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(may_write_rules),
):
    refusal = _absorb_refusal(admin)
    if refusal is not None:
        await _refuse(db, status.HTTP_403_FORBIDDEN, refusal)
    now = panel_clock()

    async def write() -> rules_crud.AbsorbOutcome:
        await _lock(db)
        await _require_visible(db, rule_id, admin)
        try:
            outcome = await rules_crud.absorb_personal(db, rule_id, dry_run=payload.dry_run, now=now)
            if payload.dry_run:
                await db.rollback()
            else:
                await db.commit()
        except rules_crud.RuleNotFound:
            await _refuse(db, status.HTTP_404_NOT_FOUND, RULE_NOT_FOUND)
        return outcome

    outcome = await _retried(db, write)
    if not payload.dry_run:
        speed_push.nudge_reconcile()
    return AbsorbResult(
        matching=outcome.matching,
        differing=outcome.differing,
        rule_active_now=outcome.rule_active_now,
        uncapped_until_window_opens=outcome.uncapped_until_window_opens,
        moved=outcome.moved,
    )
