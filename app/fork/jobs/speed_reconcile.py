import asyncio

from app import on_shutdown, on_startup
from app.fork.operation import speed_push
from config import runtime_settings

ROUND_INTERVAL_SECONDS = 10.0
ROUND_TIMEOUT_SECONDS = 60.0

_reconcile_tasks: list[asyncio.Task] = []


async def _reconcile_forever() -> None:
    wake = speed_push.wake_event()
    while True:
        wake.clear()
        try:
            async with asyncio.timeout(ROUND_TIMEOUT_SECONDS):
                await speed_push.run_speed_reconcile()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            speed_push.logger.warning(f"speed caps were not reconciled this round and are retried: {exc}")
        try:
            async with asyncio.timeout(ROUND_INTERVAL_SECONDS):
                await wake.wait()
        except TimeoutError:
            pass


@on_startup
async def start_speed_reconcile():
    if not runtime_settings.role.runs_node:
        return
    _reconcile_tasks.append(asyncio.create_task(_reconcile_forever(), name="speed_cap_reconcile"))


@on_shutdown
async def stop_speed_reconcile():
    running = list(_reconcile_tasks)
    _reconcile_tasks.clear()
    for task in running:
        task.cancel()
    if running:
        await asyncio.gather(*running, return_exceptions=True)
    await speed_push.cancel_pushes()
