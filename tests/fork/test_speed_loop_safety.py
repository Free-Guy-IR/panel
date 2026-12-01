import asyncio
import logging
import threading
import time
from types import SimpleNamespace

from app.fork.operation import speed_push
from app.fork.operation.node_extras import NodeExtraCoresMixin


async def _take(lock: asyncio.Lock) -> None:
    async with lock:
        pass


def _contend_on_two_loops(lock_of) -> None:
    async def contend() -> None:
        lock = lock_of()
        async with lock:
            waiter = asyncio.create_task(_take(lock))
            await asyncio.sleep(0)
        await waiter

    asyncio.run(contend())
    asyncio.run(contend())


def test_a_node_lock_contended_on_an_earlier_loop_still_works_on_the_next():
    state = speed_push.DeliveryState()

    _contend_on_two_loops(lambda: state.lock(7))


def test_the_database_lock_contended_on_an_earlier_loop_still_works_on_the_next():
    state = speed_push.DeliveryState()

    _contend_on_two_loops(lambda: state.database)


def test_a_reconcile_request_after_the_job_loop_died_does_not_raise(monkeypatch):
    monkeypatch.setattr(speed_push, "_state", speed_push.DeliveryState())
    dead = asyncio.new_event_loop()
    parked: list[asyncio.Task] = []

    async def park_the_job() -> None:
        parked.append(asyncio.get_running_loop().create_task(speed_push.wake_event().wait()))
        await asyncio.sleep(0)

    dead.run_until_complete(park_the_job())
    dead.close()
    parked[0]._log_destroy_pending = False

    async def connect() -> None:
        speed_push.request_speed_reconcile(5)

    asyncio.run(connect())
    assert 5 in speed_push._state.requested


def test_a_reconcile_request_from_another_thread_wakes_the_job_at_once(monkeypatch):
    monkeypatch.setattr(speed_push, "_state", speed_push.DeliveryState())
    parked = threading.Event()
    waited: list[float] = []

    async def job() -> None:
        wake = speed_push.wake_event()
        started = time.monotonic()
        parked.set()
        try:
            async with asyncio.timeout(3):
                await wake.wait()
        except TimeoutError:
            pass
        waited.append(time.monotonic() - started)

    runner = threading.Thread(target=asyncio.run, args=(job(),))
    runner.start()
    assert parked.wait(5)
    time.sleep(0.05)

    async def connect() -> None:
        speed_push.request_speed_reconcile(9)

    asyncio.run(connect())
    runner.join(5)
    assert waited and waited[0] < 1


async def test_a_failing_speed_hook_does_not_fail_the_connect(monkeypatch, caplog):
    def broken(node_id: int) -> None:
        raise RuntimeError(f"wake of node {node_id} failed")

    monkeypatch.setattr(speed_push, "request_speed_reconcile", broken)
    node = SimpleNamespace(id=41, name="hooked")

    with caplog.at_level(logging.ERROR):
        problems = await NodeExtraCoresMixin._add_extra_cores(SimpleNamespace(), node, None)

    assert problems == ""
    messages = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
    assert any("node 41" in message and "wake of node 41 failed" in message for message in messages)
