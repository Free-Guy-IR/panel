import asyncio
import itertools
import time
import weakref
from collections.abc import Awaitable, Callable
from contextvars import ContextVar

from packaging.version import InvalidVersion, Version
from PasarGuardNodeBridge import NodeAPIError, PasarGuardNode
from PasarGuardNodeBridge.common import service_pb2 as service
from sqlalchemy import select

from app import notification
from app.db import AsyncSession, GetDB
from app.db.crud.node import get_inbounds_usage as fetch_inbounds_usage, get_node_by_id, get_nodes
from app.db.models import CoreConfig, Node, NodeStatus, User
from app.fork.cores.singbox_guard import singbox_index_keyed_inbounds, unsafe_singbox_node_message
from app.fork.crud.group_scope import user_in_allowed_groups
from app.fork.operation.node_messages import describe_error
from app.fork.operation.node_snapshots import check_fence, full_sync_fence, node_users_loader, resolve_users
from app.fork.operation.usage_guard import usage_aggregation_guard
from app.models.admin import AdminDetails
from app.models.core import CoreType
from app.models.node import InboundUsageQuery, NodeListQuery, NodeNotification
from app.models.stats import USAGE_RECORD_GRANULARITY, InboundUsageStatsList
from app.node import UserSyncPreemptedError, node_manager
from app.operation.permissions import PermissionScope, _get_resource_action, _permission_level, get_allowed_group_ids
from app.utils.logger import get_logger

logger = get_logger("node-operation")

_CONNECT_LOCKS: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()


def _connect_lock(node_id: int) -> asyncio.Lock:
    lock = _CONNECT_LOCKS.get(node_id)
    if lock is None:
        lock = _CONNECT_LOCKS[node_id] = asyncio.Lock()
    return lock


def _request_speed_reconcile(node_id: int) -> None:
    try:
        from app.fork.operation.speed_push import request_speed_reconcile

        request_speed_reconcile(node_id)
    except Exception as exc:
        logger.error(f"Speed caps of node {node_id} wait for the next reconcile round: {describe_error(exc)}")


_connect_snapshots = itertools.count(1)
_pushed_snapshots: dict[int, int] = {}
_caller_snapshot: ContextVar[int | None] = ContextVar("connect_snapshot", default=None)


def connect_snapshot() -> int:
    return next(_connect_snapshots)


def current_connect_snapshot() -> int:
    return _caller_snapshot.get() or connect_snapshot()


async def with_connect_snapshot[Result](snapshot: int, connect: Awaitable[Result]) -> Result:
    token = _caller_snapshot.set(snapshot)
    try:
        return await connect
    finally:
        _caller_snapshot.reset(token)


def connect_snapshot_superseded(node_id: int, snapshot: int) -> bool:
    return _pushed_snapshots.get(node_id, 0) > snapshot


def note_connect_push(node_id: int, snapshot: int) -> None:
    if snapshot > _pushed_snapshots.get(node_id, 0):
        _pushed_snapshots[node_id] = snapshot


def forget_connect_pushes(node_id: int) -> None:
    _pushed_snapshots.pop(node_id, None)
    _ambiguous_starts.pop(node_id, None)


AMBIGUOUS_START_MIN_WINDOW_SECONDS = 120.0

_ambiguous_starts: dict[int, float] = {}


def ambiguous_start_window(db_node: Node) -> float:
    timeout = getattr(db_node, "default_timeout", None) or 0
    return max(AMBIGUOUS_START_MIN_WINDOW_SECONDS, 4 * float(timeout))


def note_ambiguous_start(db_node: Node) -> None:
    _ambiguous_starts[db_node.id] = time.monotonic() + ambiguous_start_window(db_node)


def ambiguous_start_pending(node_id: int) -> bool:
    return _ambiguous_starts.get(node_id, 0.0) > time.monotonic()


async def resync_while_a_start_may_land(db_node: Node, resync: Callable[[Node], Awaitable[bool]]) -> None:
    until = _ambiguous_starts.get(db_node.id)
    if until is None:
        return
    started = time.monotonic()
    if await resync(db_node) and started >= until and _ambiguous_starts.get(db_node.id) == until:
        _ambiguous_starts.pop(db_node.id, None)


L2TP_MIN_NODE_VERSION = "0.6.4"


def _node_lacks_l2tp(node_version: str) -> bool:
    if not node_version:
        return True
    try:
        return Version(node_version) < Version(L2TP_MIN_NODE_VERSION)
    except InvalidVersion:
        return True


async def _known_node_version(pg_node: PasarGuardNode) -> str:
    known = await pg_node.node_version()
    if known:
        return known
    try:
        info = await pg_node.info()
    except Exception:
        return ""
    if info is None:
        return ""
    return info.node_version or ""


def _l2tp_unsupported_message(node_version: str) -> str:
    if node_version:
        reason = f"this node runs image v{node_version}, which has no L2TP backend"
    else:
        reason = "this node did not report an image version, so L2TP support cannot be confirmed"
    return f"{reason}. Rebuild and redeploy the node image (v{L2TP_MIN_NODE_VERSION} or newer), then reconnect."


_MULTI_INSTANCE_BACKENDS = {
    CoreType.wg: service.BackendType.WIREGUARD,
    CoreType.singbox: service.BackendType.SING_BOX,
    CoreType.openvpn: service.BackendType.OPEN_VPN,
    CoreType.l2tp: service.BackendType.L2TP,
}

_BACKEND_TYPE_BY_CORE = {CoreType.xray: service.BackendType.XRAY, **_MULTI_INSTANCE_BACKENDS}


class NodeExtraCoresMixin:
    @classmethod
    async def _write_late_connect(cls, node_id: int, result: dict) -> bool:
        message = result.get("message") or ""
        async with GetDB() as db:
            written = await cls._update_single_node_status(
                db,
                node_id,
                result["status"],
                message=message,
                xray_version=result.get("xray_version") or "",
                node_version=result.get("node_version") or "",
            )
            if not written or result["status"] != NodeStatus.connected or not message:
                return written
            db_node = await get_node_by_id(db, node_id, load_usage_logs=False)
        if db_node is not None:
            logger.warning(f'Node "{db_node.name}" connected but some additional cores failed: {message}')
            asyncio.create_task(notification.error_node(NodeNotification(id=node_id, name=db_node.name, message=message)))
        return written

    async def _refuse_node_write(self, db: AsyncSession, name: str, core_ids: list[int | None]) -> None:
        await db.rollback()
        wanted = {core_id for core_id in core_ids if core_id is not None}
        if wanted:
            found = set((await db.execute(select(CoreConfig.id).where(CoreConfig.id.in_(wanted)))).scalars().all())
            if wanted - found:
                await self.raise_error(message="Core config not found", code=404, db=db)
        await self.raise_error(message=f'Node "{name}" already exists', code=409, db=db)

    @staticmethod
    def _node_core_ids(db_node: Node) -> list[int]:
        core_ids = [getattr(db_node, "core_config_id", None) or 1]
        for core_id in getattr(db_node, "additional_core_config_ids", None) or []:
            if core_id not in core_ids:
                core_ids.append(core_id)
        return core_ids

    async def _validate_additional_cores(
        self, db: AsyncSession, core_ids: list[int] | None, primary_id: int | None
    ) -> None:
        if not core_ids:
            return

        allowed = ", ".join(sorted(core_type.value for core_type in _MULTI_INSTANCE_BACKENDS))
        primary_core = await self.get_validated_core_config(db, primary_id or 1)
        taken_types = {primary_core.type: primary_core.name}
        seen = set()

        for core_id in core_ids:
            if core_id == (primary_id or 1):
                await self.raise_error(message="A core cannot be both the primary and an additional core", code=400)
            if core_id in seen:
                await self.raise_error(message=f"Core {core_id} is listed twice as an additional core", code=400)
            seen.add(core_id)

            db_core = await self.get_validated_core_config(db, core_id)
            if db_core.type not in _MULTI_INSTANCE_BACKENDS:
                await self.raise_error(
                    message=f'Core "{db_core.name}" is a "{db_core.type.value}" core; only {allowed} cores can run alongside another core',
                    code=400,
                )
            if db_core.type in taken_types:
                await self.raise_error(
                    message=f'A node can run only one "{db_core.type.value}" core, and "{taken_types[db_core.type]}" already uses it',
                    code=400,
                )
            taken_types[db_core.type] = db_core.name

    @classmethod
    async def _resync_node_users(cls, db: AsyncSession, db_node: Node) -> bool:
        if _connect_lock(db_node.id).locked():
            return False
        async with _connect_lock(db_node.id):
            cores_by_id, users_by_core = await cls._get_core_users_map(db, set(cls._node_core_ids(db_node)), lazy=True)
            users = node_users_loader(
                users_by_core.get(getattr(db_node, "core_config_id", None) or 1, []),
                cls._extra_cores_for(db_node, cores_by_id, users_by_core),
            )
            try:
                synced = await node_manager.sync_full(db_node.id, users, flush_pending=True)
            except UserSyncPreemptedError as exc:
                logger.info(f"[{db_node.name}] User list push after attaching was preempted: {exc}")
                return False
            if synced is None:
                return False
            cls._pending_user_sync.discard(db_node.id)
            return True

    @classmethod
    def _extra_cores_for(cls, db_node: Node, cores_by_id: dict, users_by_core: dict) -> list[tuple]:
        primary_id = getattr(db_node, "core_config_id", None) or 1
        return [
            (core_id, cores_by_id.get(core_id), users_by_core.get(core_id, []))
            for core_id in cls._node_core_ids(db_node)
            if core_id != primary_id
        ]

    @staticmethod
    async def _running_backend_types(pg_node: PasarGuardNode) -> set:
        try:
            listed = await pg_node.list_backends()
        except Exception:
            return set()
        if listed is None:
            return set()

        known = set(_BACKEND_TYPE_BY_CORE.values())
        running, unknown = set(), []
        for backend_type in listed.types:
            if backend_type in known:
                running.add(backend_type)
            else:
                unknown.append(backend_type)
        if unknown:
            logger.info(f"Node reports backend type(s) this panel does not manage, leaving them alone: {unknown}")
        return running

    @staticmethod
    async def _resolve_core_without_users(core_id: int):
        from app.core.manager import core_manager

        resolved = await core_manager.get_cores({core_id, 1})
        return resolved.get(core_id) or resolved.get(1)

    @classmethod
    async def _reconcile_extra_cores(cls, db: AsyncSession, pg_node: PasarGuardNode, db_node: Node) -> str:
        if _connect_lock(db_node.id).locked():
            return ""
        async with _connect_lock(db_node.id):
            if await node_manager.get_node(db_node.id) is not pg_node:
                return ""
            primary_id = getattr(db_node, "core_config_id", None) or 1
            extra_ids = [core_id for core_id in cls._node_core_ids(db_node) if core_id != primary_id]
            cores_by_id, users_by_core = (
                await cls._get_core_users_map(db, set(extra_ids), lazy=True) if extra_ids else ({}, {})
            )
            primary_core = await cls._resolve_core_without_users(primary_id)

            extra_cores = [
                (core_id, cores_by_id.get(core_id), users_by_core.get(core_id, [])) for core_id in extra_ids
            ]
            running = await cls._running_backend_types(pg_node)
            problems = [
                await cls._remove_surplus_backends(
                    pg_node,
                    db_node,
                    extra_cores,
                    primary_core.type if primary_core is not None else None,
                    running=running,
                )
            ]
            if set(cls._desired_extra_backends(extra_cores)) - running:
                async with full_sync_fence(pg_node) as held:
                    problems.append(
                        await cls._add_extra_cores(pg_node, db_node, extra_cores, held=held, running=running)
                    )
            return "; ".join(p for p in problems if p)[:1024]

    @staticmethod
    def _desired_extra_backends(extra_cores: list[tuple] | None) -> dict:
        desired = {}
        for core_id, extra_core, extra_users in extra_cores or []:
            if extra_core is None:
                continue
            backend_type = _MULTI_INSTANCE_BACKENDS.get(extra_core.type)
            if backend_type is not None:
                desired[backend_type] = (core_id, extra_core, extra_users)
        return desired

    @classmethod
    async def _remove_surplus_backends(
        cls,
        pg_node: PasarGuardNode,
        db_node: Node,
        extra_cores: list[tuple] | None,
        primary_core_type,
        *,
        running: set | None = None,
    ) -> str:
        primary_type = _BACKEND_TYPE_BY_CORE.get(primary_core_type)
        if primary_type is None:
            logger.warning(
                f'Not reconciling backends on "{db_node.name}": its primary core type is unknown, '
                f"so a surplus backend cannot be told apart from the primary one"
            )
            return ""

        if running is None:
            running = await cls._running_backend_types(pg_node)
        if not running:
            return ""

        desired = set(cls._desired_extra_backends(extra_cores))
        problems = []

        for backend_type in sorted(running, key=lambda item: int(item)):
            if backend_type in desired or backend_type == primary_type:
                continue
            try:
                await pg_node.remove_backend(backend_type=backend_type)
                logger.info(f'Removed backend "{backend_type}" from "{db_node.name}" node; it is no longer assigned')
            except NodeAPIError as e:
                problems.append(f"removing {backend_type}: {e.detail}")
            except Exception as e:
                problems.append(f"removing {backend_type}: {e}")

        return "; ".join(problems)

    @classmethod
    async def _add_extra_cores(
        cls,
        pg_node: PasarGuardNode,
        db_node: Node,
        extra_cores: list[tuple] | None,
        *,
        restart_running: bool = False,
        held=None,
        running: set | None = None,
    ) -> str:
        _request_speed_reconcile(db_node.id)
        if not extra_cores:
            return ""

        problems = []
        already_running = set(running) if running is not None else await cls._running_backend_types(pg_node)

        for core_id, extra_core, extra_users in extra_cores or []:
            if extra_core is None:
                logger.warning(f'Extra core "{core_id}" for node "{db_node.name}" could not be resolved')
                problems.append(f"core {core_id} not found")
                continue

            backend_type = _MULTI_INSTANCE_BACKENDS.get(extra_core.type)
            if backend_type is None:
                problems.append(f"core {core_id} skipped ({extra_core.type.value} cannot run alongside another core)")
                continue

            if backend_type in already_running:
                if not restart_running:
                    logger.debug(f'Core "{core_id}" is already running on "{db_node.name}" node')
                    continue
                try:
                    await pg_node.remove_backend(backend_type=backend_type)
                    already_running.discard(backend_type)
                except NodeAPIError as e:
                    problems.append(f"core {core_id}: restarting backend: {e.detail}")
                    continue
                except Exception as e:
                    problems.append(f"core {core_id}: restarting backend: {e}")
                    continue

            if extra_core.type == CoreType.l2tp:
                known_version = await _known_node_version(pg_node)
                if _node_lacks_l2tp(known_version):
                    problems.append(f"core {core_id}: {_l2tp_unsupported_message(known_version)}")
                    continue

            singbox_offenders = singbox_index_keyed_inbounds(extra_core)
            if singbox_offenders:
                known_version = await _known_node_version(pg_node)
                blocked = unsafe_singbox_node_message(f"Core {core_id}", singbox_offenders, known_version)
                if blocked:
                    logger.error(f'Refusing to add a sing-box core to "{db_node.name}" node: {blocked}')
                    problems.append(f"core {core_id}: {blocked}")
                    continue

            try:
                users = await resolve_users(extra_users)
                check_fence(held)
                await pg_node.add_backend(
                    config=extra_core.to_str(),
                    backend_type=backend_type,
                    users=users,
                )
                already_running.add(backend_type)
                logger.info(f'Added {extra_core.type.value} core "{core_id}" to "{db_node.name}" node')
            except NodeAPIError as e:
                logger.error(f'Failed to add core "{core_id}" to "{db_node.name}": {e.detail}')
                problems.append(f"core {core_id}: {e.detail}")
            except Exception as e:
                logger.error(f'Failed to add core "{core_id}" to "{db_node.name}": {e}')
                problems.append(f"core {core_id}: {e}")

        return "; ".join(problems)[:1024]

    async def _validate_stats_user(self, db: AsyncSession, user_id: int, admin: AdminDetails) -> None:
        await self.get_validated_user_by_id(
            db,
            user_id,
            admin,
            load_admin=False,
            load_next_plan=False,
            load_usage_logs=False,
            load_groups=False,
            scope_action="read",
        )
        allowed_group_ids = get_allowed_group_ids(admin)
        if allowed_group_ids is None:
            return
        visible = await db.execute(
            select(User.id).where(User.id == user_id, user_in_allowed_groups(User.id, allowed_group_ids))
        )
        if visible.first() is None:
            await self.raise_error(message="User not found", code=404)

    @staticmethod
    def _user_count_scope(admin: AdminDetails) -> tuple[list[str] | None, list[int] | None]:
        if admin.is_owner:
            return None, None
        every_user = _permission_level(_get_resource_action(admin, "users", "read")) is PermissionScope.ALL
        return (None if every_user else [admin.username]), get_allowed_group_ids(admin)

    async def restart_nodes_by_ids(self, db: AsyncSession, node_ids: list[int], admin: AdminDetails) -> None:
        if not node_ids:
            return
        nodes, _ = await get_nodes(
            db,
            query=NodeListQuery(
                ids=node_ids,
                status=[NodeStatus.connected, NodeStatus.connecting, NodeStatus.error],
            ),
            load_usage_logs=False,
        )
        await self.connect_nodes_bulk(db, nodes)
        logger.info(f'Nodes {node_ids} restarted by admin "{admin.username}"')

    async def get_inbounds_usage(
        self,
        db: AsyncSession,
        query: InboundUsageQuery,
        admin: AdminDetails | None = None,
    ) -> InboundUsageStatsList:
        start, end = await self.validate_dates(
            query.start, query.end, True, period=query.period, granularity=USAGE_RECORD_GRANULARITY
        )
        async with usage_aggregation_guard(("inbounds_usage", admin.id if admin else None)):
            return await fetch_inbounds_usage(
                db,
                start,
                end,
                period=query.period,
                inbound_tag=query.inbound_tag,
                node_id=query.node_id,
            )
