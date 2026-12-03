from contextlib import contextmanager

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from app.fork.models.speed import CapState, PerNodeCapStatus
from app.fork.operation import speed_push
from app.jobs import record_usages
from tests.api import TestSession
from tests.fork.speed_helpers import SpeedNode, restamp_group_caps, seed_members
from tests.fork.test_speed_rule_source_switch import MBIT, UNCAPPED, seeds, view

try:
    from pymysql.err import OperationalError as DriverOperationalError
except ImportError:

    class DriverOperationalError(Exception):
        pass


__all__ = ["seeds"]

DEADLOCK = (1213, "Deadlock found when trying to get lock; try restarting transaction")
LOCK_WAIT = (1205, "Lock wait timeout exceeded; try restarting transaction")


def is_forget_delete(statement: str) -> bool:
    upper = statement.lstrip().upper()
    return upper.startswith("DELETE FROM FORK_NODE_CAP_STATUS") and "FORK_USER_SPEED_GROUP_CAP" in upper


class ForgetDeletes:
    def __init__(self, fault: tuple[int, str], failures: int) -> None:
        self.fault = fault
        self.failures = failures
        self.attempts = 0

    def __call__(self, conn, cursor, statement, parameters, context, executemany) -> None:
        if not is_forget_delete(statement):
            return
        self.attempts += 1
        if self.attempts <= self.failures:
            raise OperationalError(statement, parameters, DriverOperationalError(*self.fault))


@contextmanager
def failing_forget(fault: tuple[int, str], failures: int = 1):
    engine = record_usages.engine.sync_engine
    deletes = ForgetDeletes(fault, failures)
    event.listen(engine, "before_cursor_execute", deletes)
    try:
        yield deletes
    finally:
        event.remove(engine, "before_cursor_execute", deletes)


class RestampingNode(SpeedNode):
    def __init__(self, user_ids) -> None:
        super().__init__()
        self.user_ids = list(user_ids)
        self.restamped: int | None = None

    async def set_user_speeds(self, request, timeout=None):
        if request.replace_all and self.restamped is None:
            self.restamped = await restamp_group_caps(self.user_ids)
        return await super().set_user_speeds(request, timeout)


async def rows_on(node_id: int, user_ids) -> dict[int, tuple[str, int]]:
    async with TestSession() as db:
        rows = await db.execute(
            select(PerNodeCapStatus.user_id, PerNodeCapStatus.state, PerNodeCapStatus.confirmed_revision).where(
                PerNodeCapStatus.node_id == node_id, PerNodeCapStatus.user_id.in_(list(user_ids))
            )
        )
        return {user_id: (state, confirmed) for user_id, state, confirmed in rows.all()}


async def shown_on(node_id: int, user_id: int):
    (row,) = [row for row in (await view(user_id)).per_node if row.node_id == node_id]
    return row.state, row.effective


@pytest.mark.parametrize("fault", [DEADLOCK, LOCK_WAIT], ids=["deadlock", "lock-wait-timeout"])
async def test_a_failed_attempt_to_forget_covered_removals_is_retried_and_confirms_only_what_the_node_holds(
    seeds, fault
):
    gone, asleep, late, kept = await seeds.users(4)
    (node_id,) = await seeds.nodes(1)
    awake = await seeds.rule(await seeds.level(20))
    sleeping = await seeds.rule(await seeds.level(30), active=False)
    await seed_members(awake, [kept])
    behind = await seed_members(sleeping, [asleep, late])
    async with TestSession() as db:
        db.add_all(
            [
                PerNodeCapStatus(
                    node_id=node_id,
                    user_id=user_id,
                    state=CapState.not_applied,
                    revision=behind,
                    confirmed_revision=1,
                )
                for user_id in (gone, asleep, late)
            ]
        )
        await db.commit()
    node = RestampingNode([late])
    seeds.fleet.install({node_id: node})

    with failing_forget(fault) as deletes:
        await speed_push.run_speed_reconcile()

    ((listed, replace_all, snapshot_revision),) = node.requests
    assert (replace_all, listed) == (True, [(str(kept), 20 * MBIT, 0, behind - 1)])
    found = await rows_on(node_id, [gone, asleep, late, kept])
    assert gone not in found
    assert found[asleep] == (CapState.applied, snapshot_revision)
    assert found[late][1] == 1
    assert found[kept] == (CapState.applied, snapshot_revision)
    assert node.restamped > snapshot_revision
    assert deletes.attempts == 2
    assert await shown_on(node_id, asleep) == (CapState.applied, None)
    assert await shown_on(node_id, late) == (CapState.not_applied, None)
    assert node.model.enforcing(str(asleep)) == UNCAPPED
    assert node.model.enforcing(str(kept)) == (20 * MBIT, 0, ())

    await speed_push.run_speed_reconcile()

    assert node.requests[1][:2] == ([(str(late), 0, 0, node.restamped)], False)
    assert (await rows_on(node_id, [late]))[late] == (CapState.applied, node.restamped)
    assert await shown_on(node_id, late) == (CapState.applied, None)
    assert node.model.enforcing(str(late)) == UNCAPPED
