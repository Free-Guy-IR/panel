from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.manager import core_manager
from app.db import AsyncSession, get_db
from app.db.base import begin_immediate_if_sqlite
from app.db.models import CoreType, Node
from app.fork.crud import speed as speed_crud
from app.fork.crud.user_locks import lock_user_rows
from app.fork.models.speed import MAX_SPEED_LEVELS, SpeedLevel
from app.fork.operation import speed_push
from app.fork.speed_schemas import (
    EffectiveCapResponse,
    NodeCapStateResponse,
    SpeedLevelPayload,
    SpeedLevelRef,
    SpeedLevelResponse,
    SpeedLevelsResponse,
    SpeedScopePayload,
    SpeedScopeResponse,
    UserSpeedLevelPayload,
    UserSpeedResponse,
    UserSpeedRuleResponse,
)
from app.models.admin import AdminDetails
from app.operation import OperatorType
from app.operation.permissions import PermissionDenied, enforce_permission, get_allowed_group_ids
from app.operation.user import UserOperation
from app.routers.authentication import get_current, require_permission
from app.utils import responses

router = APIRouter(tags=["Speed Cap"], prefix="/api/fork", responses={401: responses._401})
user_operator = UserOperation(operator_type=OperatorType.API)

LIST_SCOPES = (("nodes", "read"), ("users", "read"))
LEVEL_NOT_FOUND = "Speed level not found"
TOO_MANY_LEVELS = f"At most {MAX_SPEED_LEVELS} speed levels can exist"
NAME_TAKEN = "A speed level with this name already exists"
LEVEL_REMOVED = "The speed level was removed while it was being assigned"
NODE_NOT_FOUND = "Node not found"
UNKNOWN_INBOUND_TAG = "Unknown inbound tag"
NODE_PICKER_SCOPES = (("nodes", "read_simple"), ("nodes", "read"))
NODE_SCOPE_DENIED = "Permission denied: limiting a speed level to chosen nodes needs nodes.read_simple or nodes.read"
TAG_SCOPE_DENIED = "Permission denied: limiting a speed level to chosen entry points needs hosts.read"


async def may_list_levels(admin: AdminDetails = Depends(get_current)) -> AdminDetails:
    for resource, action in LIST_SCOPES:
        try:
            enforce_permission(admin, resource, action)
        except PermissionDenied:
            continue
        return admin
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Permission denied: listing speed levels needs nodes.read or users.read",
    )


def as_utc(moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _level_response(level: SpeedLevel, users_using: int, rules_using: int) -> SpeedLevelResponse:
    return SpeedLevelResponse(
        id=level.id,
        name=level.name,
        down_mbps=level.down_mbps,
        up_mbps=level.up_mbps,
        users_using=users_using,
        rules_using=rules_using,
        created_at=level.created_at,
        updated_at=level.updated_at,
    )


def _in_use(users_using: int, rules_using: int) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content={
            "detail": (
                f"The speed level is assigned to {users_using} user(s) and used by {rules_using} speed rule(s); "
                "move them to another level first"
            ),
            "users_using": users_using,
            "rules_using": rules_using,
        },
    )


async def _level_usage(db: AsyncSession, level_id: int) -> tuple[int, int]:
    return await speed_crud.level_users_count(db, level_id), await speed_crud.level_rules_count(db, level_id)


async def _refuse(db: AsyncSession, code: int, detail: str):
    await db.rollback()
    raise HTTPException(status_code=code, detail=detail)


def _xray_wireguard_tags(core) -> frozenset[str]:
    if core.type != CoreType.xray:
        return frozenset()
    return frozenset(tag for tag, inbound in core.inbounds_by_tag.items() if inbound.get("protocol") == "wireguard")


async def _core_reach() -> dict[int, speed_crud.CoreReach]:
    return {
        core_id: speed_crud.CoreReach(core.type, frozenset(core.inbounds), _xray_wireguard_tags(core))
        for core_id, core in (await core_manager.get_cores()).items()
    }


def _scope_response(scope: speed_crud.Scope | None) -> SpeedScopeResponse | None:
    if scope is None:
        return None
    return SpeedScopeResponse(
        node_ids=sorted(scope.nodes) if scope.nodes is not None else None,
        inbound_tags=list(scope.inbound_tags) or None,
    )


async def _requested_scope(db: AsyncSession, scope: SpeedScopePayload | None, admin: AdminDetails) -> speed_crud.Scope:
    if scope is None:
        return speed_crud.EVERYWHERE
    if scope.node_ids is not None and not any(_may(admin, *picker) for picker in NODE_PICKER_SCOPES):
        await _refuse(db, status.HTTP_403_FORBIDDEN, NODE_SCOPE_DENIED)
    if scope.inbound_tags is not None and not _may(admin, "hosts", "read"):
        await _refuse(db, status.HTTP_403_FORBIDDEN, TAG_SCOPE_DENIED)
    nodes = None
    if scope.node_ids is not None:
        nodes = frozenset(scope.node_ids)
        found = set((await db.execute(select(Node.id).where(Node.id.in_(sorted(nodes))))).scalars().all())
        missing = sorted(nodes - found)
        if missing:
            await _refuse(db, status.HTTP_404_NOT_FOUND, f"{NODE_NOT_FOUND}: {', '.join(map(str, missing))}")
    tags = speed_crud.entry_points(scope.inbound_tags)
    if tags:
        known = set(await core_manager.get_inbounds())
        unknown = [tag for tag in tags if tag not in known]
        if unknown:
            await _refuse(db, status.HTTP_400_BAD_REQUEST, f"{UNKNOWN_INBOUND_TAG}: {', '.join(unknown)}")
    return speed_crud.Scope(nodes, tags)


def _may(admin: AdminDetails, resource: str, action: str) -> bool:
    try:
        enforce_permission(admin, resource, action)
    except PermissionDenied:
        return False
    return True


def _effective(cap: speed_crud.EffectiveCap | None) -> EffectiveCapResponse | None:
    if cap is None:
        return None
    return EffectiveCapResponse(down_mbps=cap.down_mbps, up_mbps=cap.up_mbps, inbound_tags=list(cap.inbound_tags))


def _node_row(
    node: speed_crud.NodeCapView, names: bool, states: bool, hidden: frozenset[int] = frozenset()
) -> NodeCapStateResponse:
    return NodeCapStateResponse(
        node_id=node.node_id,
        node_name=node.node_name if names else None,
        state=node.state if states else None,
        reason=node.reason if states else None,
        confirmed_at=node.confirmed_at if states else None,
        uncapped_backends=node.uncapped_backends if states else None,
        effective=_effective(node.effective) if states else None,
        from_rules=[rule_id for rule_id in node.from_rules if rule_id not in hidden] if states else None,
        warnings=list(node.warnings) if states else None,
    )


def _user_rule(rule: speed_crud.UserRuleView) -> UserSpeedRuleResponse:
    return UserSpeedRuleResponse(
        id=rule.id,
        name=rule.name,
        active_now=rule.active_now,
        active_applied=rule.active_applied,
        next_change_at=as_utc(rule.next_change_at),
        overridden=rule.overridden,
    )


async def _rules_hidden_from(db: AsyncSession, admin: AdminDetails, rule_ids: list[int]) -> frozenset[int]:
    allowed = get_allowed_group_ids(admin)
    if allowed is None or not rule_ids:
        return frozenset()
    from app.fork.routers.speed_rules import _visible_rule_ids

    return frozenset(set(rule_ids) - await _visible_rule_ids(db, allowed, rule_ids))


async def _user_speed(db: AsyncSession, username: str, user_id: int, admin: AdminDetails) -> UserSpeedResponse:
    view = await speed_crud.user_cap_view(db, user_id, await _core_reach())
    hidden = await _rules_hidden_from(db, admin, [rule.id for rule in view.rules])
    level = view.level
    states = _may(admin, "nodes", "read")
    names = states or _may(admin, "nodes", "read_simple")
    return UserSpeedResponse(
        username=username,
        level=SpeedLevelRef(id=level.id, name=level.name) if level is not None else None,
        down_mbps=level.down_mbps if level is not None else None,
        up_mbps=level.up_mbps if level is not None else None,
        cap_revision=view.cap_revision,
        scope=_scope_response(view.scope),
        source=view.source,
        rules=[_user_rule(rule) for rule in view.rules if rule.id not in hidden],
        per_node=[_node_row(node, names, states, hidden) for node in view.per_node],
    )


@router.get("/speed-levels", response_model=SpeedLevelsResponse)
async def list_speed_levels(
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(may_list_levels),
):
    levels = await speed_crud.levels_with_counts(db)
    return SpeedLevelsResponse(
        levels=[_level_response(level, users, rules) for level, users, rules in levels], max_levels=MAX_SPEED_LEVELS
    )


@router.post("/speed-levels", response_model=SpeedLevelResponse, status_code=status.HTTP_201_CREATED)
async def create_speed_level(
    payload: SpeedLevelPayload,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("nodes", "update")),
):
    await begin_immediate_if_sqlite(db)
    await speed_crud.lock_commit_counter(db)
    if await speed_crud.count_levels(db) >= MAX_SPEED_LEVELS:
        await _refuse(db, status.HTTP_409_CONFLICT, TOO_MANY_LEVELS)
    if await speed_crud.level_name_taken(db, payload.name):
        await _refuse(db, status.HTTP_409_CONFLICT, NAME_TAKEN)
    level = await speed_crud.add_level(db, payload.name, payload.down_mbps, payload.up_mbps)
    try:
        await db.commit()
    except IntegrityError:
        await _refuse(db, status.HTTP_409_CONFLICT, NAME_TAKEN)
    return _level_response(level, 0, 0)


@router.put("/speed-levels/{level_id}", response_model=SpeedLevelResponse)
async def edit_speed_level(
    level_id: int,
    payload: SpeedLevelPayload,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("nodes", "update")),
):
    await begin_immediate_if_sqlite(db)
    await speed_crud.lock_commit_counter(db)
    level = await speed_crud.get_level(db, level_id, for_update=True)
    if level is None:
        await _refuse(db, status.HTTP_404_NOT_FOUND, LEVEL_NOT_FOUND)
    if await speed_crud.level_name_taken(db, payload.name, exclude_id=level_id):
        await _refuse(db, status.HTTP_409_CONFLICT, NAME_TAKEN)
    caps_changed = (level.down_mbps, level.up_mbps) != (payload.down_mbps, payload.up_mbps)
    level.name = payload.name
    level.down_mbps = payload.down_mbps
    level.up_mbps = payload.up_mbps
    level.updated_at = datetime.now(UTC)
    await db.flush()
    plans, fanned_out = await speed_crud.restamp_level(db, level) if caps_changed else ([], False)
    users_using, rules_using = await _level_usage(db, level_id)
    try:
        await db.commit()
    except IntegrityError:
        await _refuse(db, status.HTTP_409_CONFLICT, NAME_TAKEN)
    if plans:
        speed_push.schedule_push(plans)
    if fanned_out:
        speed_push.nudge_reconcile()
    return _level_response(level, users_using, rules_using)


@router.delete("/speed-levels/{level_id}")
async def delete_speed_level(
    level_id: int,
    db: AsyncSession = Depends(get_db),
    _: AdminDetails = Depends(require_permission("nodes", "update")),
):
    await begin_immediate_if_sqlite(db)
    await speed_crud.lock_commit_counter(db)
    level = await speed_crud.get_level(db, level_id, for_update=True)
    if level is None:
        await _refuse(db, status.HTTP_404_NOT_FOUND, LEVEL_NOT_FOUND)
    users_using, rules_using = await _level_usage(db, level_id)
    if users_using or rules_using:
        await db.rollback()
        return _in_use(users_using, rules_using)
    await db.delete(level)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return _in_use(*await _level_usage(db, level_id))
    return {"id": level_id}


@router.put("/users/{username}/speed-level", response_model=UserSpeedResponse)
async def assign_speed_level(
    username: str,
    payload: UserSpeedLevelPayload,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "update")),
):
    db_user = await user_operator.get_validated_user(
        db,
        username,
        admin,
        load_admin=False,
        load_next_plan=False,
        load_usage_logs=False,
        load_groups=False,
        scope_action="update",
    )
    user_id, name = db_user.id, db_user.username
    scope = await _requested_scope(db, payload.scope, admin) if payload.level_id is not None else speed_crud.EVERYWHERE
    await begin_immediate_if_sqlite(db)
    await speed_crud.lock_commit_counter(db)
    await lock_user_rows(db, [user_id])
    level = None
    if payload.level_id is not None:
        level = await speed_crud.get_level(db, payload.level_id)
        if level is None:
            await _refuse(db, status.HTTP_404_NOT_FOUND, LEVEL_NOT_FOUND)
    try:
        plans = await speed_crud.assign_level(db, user_id, level, scope)
        await db.commit()
    except LookupError:
        await _refuse(db, status.HTTP_404_NOT_FOUND, LEVEL_NOT_FOUND)
    except IntegrityError:
        await _refuse(db, status.HTTP_409_CONFLICT, LEVEL_REMOVED)
    if plans:
        speed_push.schedule_push(plans)
    return await _user_speed(db, name, user_id, admin)


@router.get("/users/{username}/speed", response_model=UserSpeedResponse)
async def get_user_speed(
    username: str,
    db: AsyncSession = Depends(get_db),
    admin: AdminDetails = Depends(require_permission("users", "read")),
):
    db_user = await user_operator.get_validated_user(
        db,
        username,
        admin,
        load_admin=False,
        load_next_plan=False,
        load_usage_logs=False,
        load_groups=False,
        scope_action="read",
    )
    return await _user_speed(db, db_user.username, db_user.id, admin)
