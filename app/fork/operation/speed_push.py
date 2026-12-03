import asyncio
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from functools import partial

from PasarGuardNodeBridge import Health, NodeAPIError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import GetDB
from app.db.base import begin_immediate_if_sqlite
from app.fork.crud import speed as speed_crud, speed_rules as rules_crud
from app.fork.crud.speed import DeliveryResult, Outcome
from app.fork.operation.node_connect_generation import connect_generation
from app.fork.operation.node_extras import _connect_lock
from app.fork.operation.node_messages import describe_error, scrub_credentials
from app.fork.speed_wire import (
    SpeedEntry,
    SpeedPush,
    bridge_speaks_entry_points,
    bridge_speaks_speed_caps,
    set_user_speeds_request,
)
from app.node import node_manager
from app.utils.logger import get_logger
from config import runtime_settings

UNSUPPORTED_CODES = frozenset({404, 405, 501})
SCOPED_CHUNK = 1000
PENDING_ROUNDS = 20
RECONCILE_INTERVAL_SECONDS = 300.0
HEAL_SPACING_SECONDS = 10.0
SET_USER_SPEEDS_TIMEOUT_SECONDS = 30
SET_USER_SPEEDS_DEADLINE_SECONDS = 45.0
HEALTH_TIMEOUT_SECONDS = 10.0
CANCEL_GRACE_SECONDS = 10.0
RECONCILE_CONCURRENCY = 5
RECORD_CHUNK = 500
BUILD_OFF_LOOP_ENTRIES = 2000
NO_BRIDGE_SUPPORT = "this panel's node bridge cannot send speed caps yet"
NO_ENTRY_POINT_SUPPORT = "this panel's node bridge cannot limit a cap to entry points yet"
NODE_UNSUPPORTED = "the node does not support speed caps"
NODE_UNREACHABLE = "the node could not be reached"
NODE_FAILED = "the node could not apply the caps"
NODE_DECLINED = "the node turned the request down"
NODE_SILENT = "the node sent no answer"
NODE_REFUSED_CAP = "the node refused this cap"
SEND_FAILED = "the caps could not be sent to the node"

logger = get_logger("speed-caps")


def utcnow() -> datetime:
    return datetime.now(UTC)


monotonic = time.monotonic


class SpeedCapUnsupported(Exception):
    pass


class SpeedCapNoAnswer(Exception):
    pass


class LoopBound:
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.database = asyncio.Lock()
        self.nodes: dict[int, asyncio.Lock] = {}
        self.wake = asyncio.Event()
        self.pushes: set[asyncio.Task] = set()
        self.reconciles: dict[int, asyncio.Task] = {}
        self.slots = asyncio.Semaphore(RECONCILE_CONCURRENCY)

    def forget_reconcile(self, node_id: int, done: asyncio.Task) -> None:
        if self.reconciles.get(node_id) is done:
            del self.reconciles[node_id]


class DeliveryState:
    def __init__(self) -> None:
        self.reconciled: dict[int, tuple[int, float]] = {}
        self.snapshot_revision: dict[int, int] = {}
        self.supported: dict[int, tuple[int, bool]] = {}
        self.requested: set[int] = set()
        self.heal_due: dict[int, int] = {}
        self.healed_at: dict[int, float] = {}
        self.snapshot_backoff: dict[int, tuple[float, int]] = {}
        self.bound: LoopBound | None = None

    def here(self) -> LoopBound:
        loop = asyncio.get_running_loop()
        if self.bound is None or self.bound.loop is not loop:
            self.bound = LoopBound(loop)
        return self.bound

    @property
    def database(self) -> asyncio.Lock:
        return self.here().database

    @property
    def pushes(self) -> set[asyncio.Task]:
        return self.here().pushes

    def lock(self, node_id: int) -> asyncio.Lock:
        nodes = self.here().nodes
        held = nodes.get(node_id)
        if held is None:
            held = nodes[node_id] = asyncio.Lock()
        return held

    def wake_event(self) -> asyncio.Event:
        return self.here().wake

    def nudge(self) -> None:
        bound = self.bound
        if bound is None or bound.loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is bound.loop:
            bound.wake.set()
        else:
            bound.loop.call_soon_threadsafe(bound.wake.set)

    def note_support(self, node_id: int, supported: bool) -> None:
        self.supported[node_id] = (connect_generation(node_id), supported)

    def known_unsupported(self, node_id: int) -> bool:
        known = self.supported.get(node_id)
        return known is not None and known[0] == connect_generation(node_id) and not known[1]

    def mark_reconciled(self, node_id: int, supported: bool, snapshot_revision: int = 0) -> None:
        self.reconciled[node_id] = (connect_generation(node_id), monotonic())
        self.snapshot_revision[node_id] = max(self.snapshot_revision.get(node_id, 0), snapshot_revision)
        self.note_support(node_id, supported)
        self.requested.discard(node_id)
        self.snapshot_backoff.pop(node_id, None)

    def snapshot_failed(self, node_id: int) -> None:
        failures = self.snapshot_backoff.get(node_id, (0.0, 0))[1] + 1
        delay = min(speed_crud.BACKOFF_BASE_SECONDS * 2 ** (failures - 1), speed_crud.BACKOFF_MAX_SECONDS)
        self.snapshot_backoff[node_id] = (monotonic() + delay, failures)
        self.requested.discard(node_id)

    def backing_off(self, node_id: int) -> bool:
        held = self.snapshot_backoff.get(node_id)
        return held is not None and monotonic() < held[0]

    def owe_heal(self, node_id: int, high_water: int) -> None:
        self.heal_due[node_id] = max(self.heal_due.get(node_id, 0), high_water)

    def heal_ready(self, node_id: int) -> bool:
        if node_id not in self.heal_due or self.backing_off(node_id):
            return False
        last = self.healed_at.get(node_id)
        return last is None or monotonic() - last >= HEAL_SPACING_SECONDS

    def needs_snapshot(self, node_id: int, fanout: int = 0) -> bool:
        if node_id in self.requested:
            return True
        if self.backing_off(node_id):
            return False
        done = self.reconciled.get(node_id)
        if done is None or done[0] != connect_generation(node_id):
            return True
        if self.snapshot_revision.get(node_id, 0) < fanout:
            return True
        return monotonic() - done[1] >= RECONCILE_INTERVAL_SECONDS


_state = DeliveryState()


def request_speed_reconcile(node_id: int) -> None:
    _state.requested.add(node_id)
    _state.nudge()


def wake_event() -> asyncio.Event:
    return _state.wake_event()


def nudge_reconcile() -> None:
    _state.nudge()


async def send_set_user_speeds(
    pg_node, entries: Sequence[SpeedEntry], *, replace_all: bool = False, snapshot_revision: int = 0
):
    method = getattr(pg_node, "set_user_speeds", None)
    if method is None or not bridge_speaks_speed_caps():
        raise SpeedCapUnsupported(NO_BRIDGE_SUPPORT)
    build = partial(set_user_speeds_request, entries, replace_all=replace_all, snapshot_revision=snapshot_revision)
    request = await asyncio.to_thread(build) if len(entries) > BUILD_OFF_LOOP_ENTRIES else build()
    try:
        response = await asyncio.wait_for(
            method(request, timeout=SET_USER_SPEEDS_TIMEOUT_SECONDS), SET_USER_SPEEDS_DEADLINE_SECONDS
        )
    except TimeoutError as exc:
        raise NodeAPIError(-1, f"SetUserSpeeds did not finish within {SET_USER_SPEEDS_DEADLINE_SECONDS:g}s") from exc
    except NodeAPIError as exc:
        if exc.code in UNSUPPORTED_CODES:
            raise SpeedCapUnsupported(NODE_UNSUPPORTED) from exc
        raise
    if response is None:
        raise SpeedCapNoAnswer("the node sent no answer to SetUserSpeeds")
    return response


def _failure(node_id: int, exc: BaseException) -> str:
    logger.warning(f"node {node_id} did not take the speed caps: {describe_error(exc)}")
    if isinstance(exc, SpeedCapNoAnswer):
        return NODE_SILENT
    if not isinstance(exc, NodeAPIError):
        return SEND_FAILED
    if exc.code <= 0:
        return NODE_UNREACHABLE
    if exc.code >= 500:
        return NODE_FAILED
    return NODE_DECLINED


async def _healthy(pg_node) -> bool:
    try:
        return await asyncio.wait_for(pg_node.get_health(), HEALTH_TIMEOUT_SECONDS) == Health.HEALTHY
    except Exception:
        return False


def _user_chunks(outcomes: Sequence[Outcome], size: int = RECORD_CHUNK) -> list[list[Outcome]]:
    chunks: list[list[Outcome]] = []
    users = 0
    last = None
    for outcome in sorted(outcomes, key=lambda item: (item.user_id, item.entry.revision)):
        if outcome.user_id != last:
            if not chunks or users == size:
                chunks.append([])
                users = 0
            users += 1
            last = outcome.user_id
        chunks[-1].append(outcome)
    return chunks


async def _record_chunk(node_id: int, chunk: list[Outcome], conn) -> None:
    if conn.dialect.name == "sqlite":
        await conn.execute(text("BEGIN IMMEDIATE"))
    db = AsyncSession(bind=conn, expire_on_commit=False)
    try:
        await speed_crud.record_outcomes(db, node_id, chunk, utcnow())
        await db.flush()
    finally:
        await db.close()


async def _forget_covered(node_id: int, snapshot_revision: int, listed: set[int], conn) -> None:
    if conn.dialect.name == "sqlite":
        await conn.execute(text("BEGIN IMMEDIATE"))
    db = AsyncSession(bind=conn, expire_on_commit=False)
    try:
        await speed_crud.forget_covered_removals(db, node_id, snapshot_revision, listed, utcnow())
        await db.flush()
    finally:
        await db.close()


async def _forget(node_id: int, snapshot_revision: int, listed: set[int]) -> None:
    from app.jobs.record_usages import run_in_retried_transaction

    try:
        async with _state.database:
            await run_in_retried_transaction(partial(_forget_covered, node_id, snapshot_revision, listed))
    except Exception as exc:
        logger.warning(
            f"node {node_id} took the speed-cap snapshot but its covered removals stay listed: {describe_error(exc)}"
        )


async def _record(node_id: int, outcomes: list[Outcome]) -> None:
    from app.jobs.record_usages import run_in_retried_transaction

    for chunk in _user_chunks(outcomes):
        try:
            async with _state.database:
                await run_in_retried_transaction(partial(_record_chunk, node_id, chunk))
        except Exception as exc:
            logger.warning(
                f"speed caps for node {node_id} were sent but their state was not recorded: {describe_error(exc)}"
            )
            return
        await asyncio.sleep(0)


def _outcomes(entries: Sequence[SpeedEntry], result: DeliveryResult, reason: str | None = None) -> list[Outcome]:
    return [Outcome(speed_crud.user_id_of(entry), entry, result, reason) for entry in entries]


async def _counter() -> int:
    async with _state.database, GetDB() as db:
        return await speed_crud.read_commit_revision(db)


def _rejections(node_id: int, entries: Sequence[SpeedEntry], response) -> dict[str, str]:
    listed = {entry.email for entry in entries}
    refused = [rejection for rejection in response.rejected if rejection.email in listed]
    if refused:
        first = refused[0]
        logger.warning(
            f"node {node_id} refused {len(refused)} speed cap(s); user {first.email}: {scrub_credentials(first.reason)}"
        )
    return {rejection.email: NODE_REFUSED_CAP for rejection in refused}


def _answered(
    node_id: int, entries: Sequence[SpeedEntry], response, *, snapshot_revision: int = 0, acknowledged: bool = True
) -> list[Outcome]:
    refused = _rejections(node_id, entries, response)
    stale = set(response.stale)
    outcomes = []
    for entry in entries:
        user_id = speed_crud.user_id_of(entry)
        if entry.email in refused:
            outcomes.append(Outcome(user_id, entry, DeliveryResult.rejected, refused[entry.email]))
        elif acknowledged and entry.email not in stale:
            confirmed = max(entry.revision, snapshot_revision)
            outcomes.append(Outcome(user_id, entry, DeliveryResult.accepted, confirmed_revision=confirmed))
    return outcomes


async def _ahead(node_id: int, response) -> bool:
    counter = await _counter()
    if response.high_water <= counter:
        return False
    logger.warning(
        f"node {node_id} holds speed-cap revision {response.high_water}, above the panel counter {counter}; "
        "sending the node a healing snapshot"
    )
    _state.owe_heal(node_id, response.high_water)
    return True


async def _sendable(node_id: int, entries: Sequence[SpeedEntry]) -> list[SpeedEntry]:
    if bridge_speaks_entry_points():
        return list(entries)
    held_back = [entry for entry in entries if entry.inbound_tags]
    if held_back:
        await _record(node_id, _outcomes(held_back, DeliveryResult.unsupported, NO_ENTRY_POINT_SUPPORT))
    return [entry for entry in entries if not entry.inbound_tags]


async def _colliding(entries: Sequence[SpeedEntry], response) -> list[SpeedEntry]:
    stale = set(response.stale)
    listed = [entry for entry in entries if entry.email in stale]
    if not listed:
        return []
    async with _state.database, GetDB() as db:
        current = await speed_crud.cap_revisions(db, [speed_crud.user_id_of(entry) for entry in listed])
    return [
        entry
        for entry in listed
        if current.get(speed_crud.user_id_of(entry)) == entry.revision
        or (entry.clears and speed_crud.user_id_of(entry) not in current)
    ]


async def _deliver(node_id: int, pg_node, entries: Sequence[SpeedEntry]) -> DeliveryResult:
    entries = await _sendable(node_id, entries)
    if not entries:
        return DeliveryResult.accepted
    try:
        response = await send_set_user_speeds(pg_node, entries)
    except SpeedCapUnsupported as exc:
        _state.note_support(node_id, False)
        await _record(node_id, _outcomes(entries, DeliveryResult.unsupported, str(exc)))
        return DeliveryResult.unsupported
    except Exception as exc:
        await _record(node_id, _outcomes(entries, DeliveryResult.transient, _failure(node_id, exc)))
        return DeliveryResult.transient
    _state.note_support(node_id, True)
    ahead = await _ahead(node_id, response)
    await _record(node_id, _answered(node_id, entries, response, acknowledged=not ahead))
    colliding = [] if ahead else await _colliding(entries, response)
    if colliding:
        logger.info(
            f"node {node_id} holds {len(colliding)} of these current speed-cap revisions with other caps; "
            "sending the node a healing snapshot"
        )
        _state.owe_heal(node_id, response.high_water)
    if ahead or colliding:
        if _state.heal_ready(node_id):
            await _heal(node_id, pg_node)
        return DeliveryResult.transient
    return DeliveryResult.accepted


async def _heal(node_id: int, pg_node) -> DeliveryResult:
    high_water = _state.heal_due.pop(node_id, 0)
    _state.healed_at[node_id] = monotonic()
    async with _state.database, GetDB() as db:
        await begin_immediate_if_sqlite(db)
        snapshot_revision, entries = await speed_crud.healing_snapshot(db, high_water, node_id)
        await db.commit()
    result = await _replace_all(node_id, pg_node, snapshot_revision, entries)
    if result == DeliveryResult.transient:
        _state.owe_heal(node_id, high_water)
    return result


async def _send_snapshot(node_id: int, pg_node) -> DeliveryResult:
    async with _state.database, GetDB() as db:
        await speed_crud.read_consistently(db)
        snapshot_revision, entries = await speed_crud.speed_snapshot(db, node_id)
    return await _replace_all(node_id, pg_node, snapshot_revision, entries)


async def _replace_all(node_id: int, pg_node, snapshot_revision: int, entries: Sequence[SpeedEntry]) -> DeliveryResult:
    listed = {speed_crud.user_id_of(entry) for entry in entries}
    entries = await _sendable(node_id, entries)
    try:
        response = await send_set_user_speeds(pg_node, entries, replace_all=True, snapshot_revision=snapshot_revision)
    except SpeedCapUnsupported as exc:
        _state.mark_reconciled(node_id, False, snapshot_revision)
        await _record(node_id, _outcomes(entries, DeliveryResult.unsupported, str(exc)))
        return DeliveryResult.unsupported
    except Exception as exc:
        _state.snapshot_failed(node_id)
        await _record(node_id, _outcomes(entries, DeliveryResult.transient, _failure(node_id, exc)))
        return DeliveryResult.transient
    if await _ahead(node_id, response):
        await _record(node_id, _answered(node_id, entries, response, acknowledged=False))
        return DeliveryResult.transient
    _state.mark_reconciled(node_id, True, snapshot_revision)
    await _record(node_id, _answered(node_id, entries, response, snapshot_revision=snapshot_revision))
    await _forget(node_id, snapshot_revision, listed)
    return DeliveryResult.accepted


async def _push_node(node_id: int, pg_node, pushes: Sequence[SpeedPush]) -> None:
    if not await _healthy(pg_node):
        return
    entries = [push.for_node(node_id) for push in pushes]
    async with _state.lock(node_id):
        if _state.known_unsupported(node_id):
            await _record(node_id, _outcomes(entries, DeliveryResult.unsupported, NODE_UNSUPPORTED))
            return
        for start in range(0, len(entries), SCOPED_CHUNK):
            if await _deliver(node_id, pg_node, entries[start : start + SCOPED_CHUNK]) != DeliveryResult.accepted:
                return


async def push_entries(entries: Sequence[SpeedPush]) -> None:
    if not entries:
        return
    nodes = list((await node_manager.get_nodes()).items())
    results = await asyncio.gather(
        *(_push_node(node_id, pg_node, list(entries)) for node_id, pg_node in nodes), return_exceptions=True
    )
    for (node_id, _), result in zip(nodes, results, strict=True):
        if isinstance(result, BaseException):
            logger.warning(
                f"speed caps were not pushed to node {node_id} and wait for the reconcile job: {describe_error(result)}"
            )


async def _push_quietly(entries: list[SpeedPush]) -> None:
    try:
        await push_entries(entries)
    except Exception as exc:
        logger.warning(f"speed caps wait for the reconcile job after a failed push: {describe_error(exc)}")


def schedule_push(entries: Sequence[SpeedPush]) -> None:
    if not entries or not runtime_settings.role.runs_node:
        return
    task = asyncio.create_task(_push_quietly(list(entries)), name="speed-cap-push")
    _state.pushes.add(task)
    task.add_done_callback(_state.pushes.discard)


async def _cancel_between_database_steps(running: list[asyncio.Task]) -> None:
    if not running:
        return
    database = _state.database
    try:
        await asyncio.wait_for(database.acquire(), CANCEL_GRACE_SECONDS)
        held = True
    except TimeoutError:
        held = False
        logger.warning(
            f"a speed-cap database step was still running after {CANCEL_GRACE_SECONDS:g}s and is cancelled inside it"
        )
    try:
        for task in running:
            task.cancel()
    finally:
        if held:
            database.release()
    await asyncio.gather(*running, return_exceptions=True)


async def cancel_pushes() -> None:
    await _cancel_between_database_steps([task for task in _state.pushes if not task.done()])


async def _pending(node_id: int) -> list[SpeedEntry]:
    async with _state.database, GetDB() as db:
        await speed_crud.read_consistently(db)
        return await speed_crud.pending_for_node(db, node_id, utcnow(), SCOPED_CHUNK)


async def _reconcile_node(node_id: int, pg_node, fanout: int = 0) -> None:
    if _connect_lock(node_id).locked() or not await _healthy(pg_node):
        return
    async with _state.lock(node_id):
        if _state.heal_ready(node_id):
            await _heal(node_id, pg_node)
            return
        if node_id in _state.heal_due:
            return
        if _state.needs_snapshot(node_id, fanout):
            await _send_snapshot(node_id, pg_node)
            return
        if _state.known_unsupported(node_id) or _state.backing_off(node_id):
            return
        for _ in range(PENDING_ROUNDS):
            entries = await _pending(node_id)
            if not entries or await _deliver(node_id, pg_node, entries) != DeliveryResult.accepted:
                return
            if len(entries) < SCOPED_CHUNK:
                return


async def _reconcile_in_slot(node_id: int, pg_node, slots: asyncio.Semaphore, fanout: int = 0) -> None:
    async with slots:
        try:
            await _reconcile_node(node_id, pg_node, fanout)
        except Exception as exc:
            logger.warning(f"speed caps for node {node_id} were not reconciled this round: {describe_error(exc)}")


def _start_reconcile(node_id: int, pg_node, fanout: int = 0) -> asyncio.Task:
    bound = _state.here()
    task = bound.reconciles.get(node_id)
    if task is None or task.done():
        task = bound.reconciles[node_id] = asyncio.create_task(
            _reconcile_in_slot(node_id, pg_node, bound.slots, fanout), name=f"speed-reconcile-{node_id}"
        )
        task.add_done_callback(lambda done: bound.forget_reconcile(node_id, done))
    return task


async def _fanout() -> int:
    async with _state.database, GetDB() as db:
        return await rules_crud.read_fanout(db)


async def run_speed_reconcile(wait: float | None = None) -> None:
    nodes = list((await node_manager.get_nodes()).items())
    if not nodes:
        return
    fanout = await _fanout()
    tasks = [_start_reconcile(node_id, pg_node, fanout) for node_id, pg_node in nodes]
    if tasks:
        await asyncio.wait(tasks, timeout=wait)


async def cancel_reconciles() -> None:
    await _cancel_between_database_steps([task for task in _state.here().reconciles.values() if not task.done()])
