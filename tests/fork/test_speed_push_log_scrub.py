import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from app.fork.crud import speed as speed_crud
from app.fork.crud.speed import DeliveryResult, Outcome
from app.fork.operation import speed_push

SECRET = "S3cr3tPassw0rd"
LEAKY = f"dial https://speedadmin:{SECRET}@node.example.com:62050 failed"
NODE_ID = 7


class _Spy:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def warning(self, message, *args, **kwargs) -> None:
        self.lines.append(message % args if args else message)

    info = warning


async def _async_raiser(*_args, **_kwargs):
    raise RuntimeError(LEAKY)


async def _nothing(*_args, **_kwargs):
    return None


def _entry():
    return speed_crud.cap_entry(1, 1, 10, None)


async def _state_not_recorded(monkeypatch):
    from app.jobs import record_usages

    monkeypatch.setattr(record_usages, "run_in_retried_transaction", _async_raiser)
    await speed_push._record(NODE_ID, [Outcome(1, _entry(), DeliveryResult.accepted)])


async def _covered_removals_kept(monkeypatch):
    async def same(_node_id, entries):
        return list(entries)

    async def answered(*_args, **_kwargs):
        return SimpleNamespace(rejected=[], stale=[], high_water=0)

    async def not_ahead(*_args):
        return False

    @contextlib.asynccontextmanager
    async def no_database():
        yield object()

    monkeypatch.setattr(speed_push, "_sendable", same)
    monkeypatch.setattr(speed_push, "send_set_user_speeds", answered)
    monkeypatch.setattr(speed_push, "_ahead", not_ahead)
    monkeypatch.setattr(speed_push, "_record", _nothing)
    monkeypatch.setattr(speed_push, "GetDB", no_database)
    monkeypatch.setattr(speed_crud, "forget_covered_removals", _async_raiser)
    assert await speed_push._replace_all(NODE_ID, object(), 1, [_entry()]) == DeliveryResult.accepted


async def _push_failed_on_a_node(monkeypatch):
    async def nodes():
        return {NODE_ID: object()}

    monkeypatch.setattr(speed_push.node_manager, "get_nodes", nodes)
    monkeypatch.setattr(speed_push, "_push_node", _async_raiser)
    await speed_push.push_entries([_entry()])


async def _push_failed(monkeypatch):
    monkeypatch.setattr(speed_push, "push_entries", _async_raiser)
    await speed_push._push_quietly([_entry()])


async def _reconcile_failed(monkeypatch):
    monkeypatch.setattr(speed_push, "_reconcile_node", _async_raiser)
    await speed_push._reconcile_in_slot(NODE_ID, object(), asyncio.Semaphore(1))


@pytest.mark.parametrize(
    "drive",
    [_state_not_recorded, _covered_removals_kept, _push_failed_on_a_node, _push_failed, _reconcile_failed],
    ids=["state-not-recorded", "covered-removals-kept", "push-failed-on-a-node", "push-failed", "reconcile-failed"],
)
def test_a_speed_cap_warning_never_carries_the_credentials_of_the_error_it_reports(monkeypatch, drive):
    spy = _Spy()
    monkeypatch.setattr(speed_push, "logger", spy)
    monkeypatch.setattr(speed_push, "_state", speed_push.DeliveryState())

    asyncio.run(drive(monkeypatch))

    assert spy.lines, "the path logged nothing"
    assert all(SECRET not in line for line in spy.lines), spy.lines
    assert any("node.example.com" in line for line in spy.lines), spy.lines
