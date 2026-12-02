import asyncio
from datetime import datetime

from app import on_shutdown, on_startup
from app.fork.crud import speed_rules
from app.fork.operation import speed_push
from app.fork.operation.node_messages import describe_error
from app.nats.leader import is_job_leader, needs_job_leader
from config import runtime_settings

ROUND_INTERVAL_SECONDS = 10.0
ROUND_WAIT_SECONDS = 8.0
SHORTEST_WAIT_SECONDS = 0.5

_reconcile_tasks: list[asyncio.Task] = []


def _owns_reconcile() -> bool:
    return not needs_job_leader() or is_job_leader()


def _round_wait(next_boundary: datetime | None, now: datetime) -> float:
    if next_boundary is None:
        return ROUND_INTERVAL_SECONDS
    ahead = (next_boundary - now).total_seconds()
    return min(ROUND_INTERVAL_SECONDS, max(SHORTEST_WAIT_SECONDS, ahead))


async def _refresh_rules() -> datetime | None:
    try:
        summary = await speed_rules.refresh(speed_push.utcnow())
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        speed_push.logger.warning(f"speed rules were not refreshed this round and are retried: {describe_error(exc)}")
        return None
    return summary.next_boundary


async def _sleep_until_woken(wake: asyncio.Event, seconds: float) -> None:
    try:
        async with asyncio.timeout(seconds):
            await wake.wait()
    except TimeoutError:
        pass


async def _reconcile_forever() -> None:
    wake = speed_push.wake_event()
    while True:
        wake.clear()
        next_boundary = None
        if _owns_reconcile():
            next_boundary = await _refresh_rules()
            try:
                await speed_push.run_speed_reconcile(wait=ROUND_WAIT_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                speed_push.logger.warning(
                    f"speed caps were not reconciled this round and are retried: {describe_error(exc)}"
                )
        await _sleep_until_woken(wake, _round_wait(next_boundary, speed_push.utcnow()))


@on_startup
async def start_speed_reconcile():
    if not runtime_settings.role.runs_node:
        return
    _reconcile_tasks.append(asyncio.create_task(_reconcile_forever(), name="speed_cap_reconcile"))


@on_shutdown
async def stop_speed_reconcile():
    running = list(_reconcile_tasks)
    _reconcile_tasks.clear()
    await speed_push._cancel_between_database_steps([task for task in running if not task.done()])
    await asyncio.gather(*running, return_exceptions=True)
    await speed_push.cancel_reconciles()
    await speed_push.cancel_pushes()
