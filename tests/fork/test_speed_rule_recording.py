from contextlib import contextmanager
from datetime import UTC, datetime as dt
from uuid import uuid4

from PasarGuardNodeBridge import NodeAPIError
from sqlalchemy import delete, event, insert, select

from app.db.models import User
from app.fork.crud import speed as speed_crud
from app.fork.models.speed import PerNodeCapStatus
from app.fork.models.speed_rules import SpeedRuleMember, UserSpeedGroupCap
from app.fork.operation import speed_push
from app.jobs import record_usages
from app.models.proxy import ProxyTable
from tests.api import TestSession
from tests.fork.speed_helpers import SpeedNode, raise_marker, restamp_group_caps, seed_members, set_rule_flags
from tests.fork.test_speed_rule_source_switch import assign, seeds, view

__all__ = ["seeds"]

STEADY_USERS = 2_000
PERIOD = speed_push.RECONCILE_INTERVAL_SECONDS + 1
HOUR_AND_A_SECOND = 3_601


class StatusUpdates:
    def __init__(self) -> None:
        self.rows = 0

    def __call__(self, conn, cursor, statement, parameters, context, executemany) -> None:
        if statement.lstrip().upper().startswith("UPDATE FORK_NODE_CAP_STATUS"):
            self.rows += len(parameters) if executemany else 1


@contextmanager
def counted_status_updates():
    engine = record_usages.engine.sync_engine
    updates = StatusUpdates()
    event.listen(engine, "before_cursor_execute", updates)
    try:
        yield updates
    finally:
        event.remove(engine, "before_cursor_execute", updates)


def as_utc(moment: dt) -> dt:
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


async def unrelated_counter_step() -> None:
    async with TestSession() as db:
        await speed_crud.lock_commit_counter(db)
        await speed_crud.next_commit_revision(db)
        await db.commit()


async def bulk_members(rule_id: int, count: int) -> list[int]:
    prefix = f"spdsteady{uuid4().hex[:6]}_"
    now = dt.now(UTC)
    settings = ProxyTable().dict(no_obj=True)
    async with TestSession() as db:
        await speed_crud.lock_commit_counter(db)
        revision = await speed_crud.next_commit_revision(db)
        await db.execute(
            insert(User.__table__),
            [{"username": f"{prefix}{index}", "created_at": now, "proxy_settings": settings} for index in range(count)],
        )
        user_ids = list((await db.execute(select(User.id).where(User.username.like(f"{prefix}%")))).scalars())
        await db.execute(
            insert(SpeedRuleMember.__table__), [{"user_id": user_id, "rule_id": rule_id} for user_id in user_ids]
        )
        await db.execute(
            insert(UserSpeedGroupCap.__table__),
            [{"user_id": user_id, "cap_revision": revision, "updated_at": now} for user_id in user_ids],
        )
        await db.commit()
    return user_ids


async def drop_bulk(user_ids: list[int]) -> None:
    async with TestSession() as db:
        for chunk in speed_crud.chunked(user_ids):
            await db.execute(delete(PerNodeCapStatus).where(PerNodeCapStatus.user_id.in_(chunk)))
            await db.execute(delete(SpeedRuleMember).where(SpeedRuleMember.user_id.in_(chunk)))
            await db.execute(delete(UserSpeedGroupCap).where(UserSpeedGroupCap.user_id.in_(chunk)))
            await db.execute(delete(User).where(User.id.in_(chunk)))
        await db.commit()


async def confirmations(node_id: int, user_ids) -> dict[int, tuple]:
    async with TestSession() as db:
        rows = await db.execute(
            select(
                PerNodeCapStatus.user_id,
                PerNodeCapStatus.state,
                PerNodeCapStatus.confirmed_revision,
                PerNodeCapStatus.confirmed_at,
            ).where(PerNodeCapStatus.node_id == node_id, PerNodeCapStatus.user_id.in_(list(user_ids)))
        )
        return {user_id: (state, confirmed, at) for user_id, state, confirmed, at in rows.all()}


async def test_a_steady_snapshot_of_two_thousand_users_rewrites_no_status_row_even_after_an_unrelated_step(seeds):
    (node_id,) = await seeds.nodes(1)
    rule_id = await seeds.rule(await seeds.level(20))
    user_ids = await bulk_members(rule_id, STEADY_USERS)
    node = SpeedNode()
    seeds.fleet.install({node_id: node})
    try:
        await speed_push.run_speed_reconcile()
        first = await confirmations(node_id, user_ids)
        assert len(first) == STEADY_USERS
        assert {state for state, _, _ in first.values()} == {"applied"}

        seeds.fleet.advance(PERIOD)
        with counted_status_updates() as steady:
            await speed_push.run_speed_reconcile()
        await unrelated_counter_step()
        seeds.fleet.advance(PERIOD)
        with counted_status_updates() as after_step:
            await speed_push.run_speed_reconcile()

        assert [replace_all for _, replace_all, _ in node.requests] == [True, True, True]
        assert node.requests[2][2] > node.requests[1][2] == node.requests[0][2]
        assert (steady.rows, after_step.rows) == (0, 0)
        assert await confirmations(node_id, user_ids) == first
    finally:
        await drop_bulk(user_ids)


async def test_a_confirmation_older_than_an_hour_is_written_again_once(seeds):
    users = await seeds.users(3)
    (node_id,) = await seeds.nodes(1)
    rule_id = await seeds.rule(await seeds.level(20))
    await seed_members(rule_id, users)
    seeds.fleet.install({node_id: SpeedNode()})
    await speed_push.run_speed_reconcile()
    first = await confirmations(node_id, users)

    seeds.fleet.advance(HOUR_AND_A_SECOND)
    with counted_status_updates() as stale:
        await speed_push.run_speed_reconcile()
    refreshed = await confirmations(node_id, users)
    seeds.fleet.advance(PERIOD)
    with counted_status_updates() as fresh:
        await speed_push.run_speed_reconcile()

    assert (stale.rows, fresh.rows) == (3, 0)
    for user_id in users:
        assert refreshed[user_id][:2] == first[user_id][:2]
        moved = as_utc(refreshed[user_id][2]) - as_utc(first[user_id][2])
        assert moved.total_seconds() >= HOUR_AND_A_SECOND
    assert await confirmations(node_id, users) == refreshed


async def test_an_unlisted_confirmation_older_than_an_hour_is_written_again_once(seeds):
    users = await seeds.users(3)
    (node_id,) = await seeds.nodes(1)
    rule_id = await seeds.rule(await seeds.level(20))
    await seed_members(rule_id, users)
    seeds.fleet.install({node_id: SpeedNode()})
    await speed_push.run_speed_reconcile()
    await set_rule_flags(rule_id, active=False)
    await raise_marker(await restamp_group_caps(users))
    await speed_push.run_speed_reconcile()
    first = await confirmations(node_id, users)
    assert {state for state, _, _ in first.values()} == {"applied"}

    seeds.fleet.advance(PERIOD)
    with counted_status_updates() as steady:
        await speed_push.run_speed_reconcile()
    seeds.fleet.advance(HOUR_AND_A_SECOND)
    with counted_status_updates() as stale:
        await speed_push.run_speed_reconcile()
    refreshed = await confirmations(node_id, users)
    seeds.fleet.advance(PERIOD)
    with counted_status_updates() as fresh:
        await speed_push.run_speed_reconcile()

    assert (steady.rows, stale.rows, fresh.rows) == (0, 1, 0)
    for user_id in users:
        assert refreshed[user_id][:2] == first[user_id][:2]
        moved = as_utc(refreshed[user_id][2]) - as_utc(first[user_id][2])
        assert moved.total_seconds() >= HOUR_AND_A_SECOND
    assert await confirmations(node_id, users) == refreshed


async def displayed(user_id: int, node_positions: dict[int, int], rule_positions: dict[int, int]):
    seen = await view(user_id)
    return (
        seen.source,
        sorted(
            (
                node_positions[node.node_id],
                node.state,
                node.reason,
                node.effective,
                tuple(rule_positions[rule_id] for rule_id in node.from_rules),
                node.warnings,
            )
            for node in seen.per_node
            if node.node_id in node_positions
        ),
    )


async def observed_scenario(seeds) -> list:
    users = await seeds.users(5)
    personal_user, switching, member, limited, asleep = users
    near, far = await seeds.nodes(2)
    twenty, fifty, ten = await seeds.level(20), await seeds.level(50, 5), await seeds.level(10)
    everywhere = await seeds.rule(twenty)
    near_only = await seeds.rule(ten, node_ids=[near], tags=["vmess"])
    sleeping = await seeds.rule(fifty, active=False)
    await seed_members(everywhere, [switching, member])
    await seed_members(near_only, [member, limited])
    await seed_members(sleeping, [asleep])
    await assign(personal_user, fifty)
    nodes = {near: SpeedNode(), far: SpeedNode()}
    seeds.fleet.install(nodes)
    node_positions = {near: 0, far: 1}
    rule_positions = {everywhere: 0, near_only: 1, sleeping: 2}
    seen = []

    async def look(step: str) -> None:
        seen.append((step, [await displayed(user_id, node_positions, rule_positions) for user_id in users]))

    await speed_push.run_speed_reconcile()
    await look("first snapshots")
    seeds.fleet.advance(PERIOD)
    await speed_push.run_speed_reconcile()
    await look("steady snapshots")
    await unrelated_counter_step()
    seeds.fleet.advance(PERIOD)
    await speed_push.run_speed_reconcile()
    await look("snapshots after an unrelated step")
    await speed_push.push_entries(await assign(switching, fifty))
    await look("personal level on a group user")
    nodes[far].error = NodeAPIError(503, "core is not started yet")
    await speed_push.push_entries(await assign(switching, None))
    await look("cleared while one node fails")
    nodes[far].error = None
    await speed_push.run_speed_reconcile()
    await look("pending retry")
    await set_rule_flags(sleeping, active=True)
    await raise_marker(await restamp_group_caps([asleep]))
    await speed_push.run_speed_reconcile()
    await look("rule woke up")
    seeds.fleet.advance(HOUR_AND_A_SECOND)
    await speed_push.run_speed_reconcile()
    await look("an hour later")
    await speed_push.push_entries(await assign(personal_user, None))
    await look("personal level cleared")
    await speed_push.run_speed_reconcile()
    await look("final round")
    return seen


async def test_every_displayed_state_is_identical_with_and_without_the_write_skip(seeds, monkeypatch):
    with monkeypatch.context() as always_write:
        always_write.setattr(speed_crud, "_fresh", lambda *args: False)
        written = await observed_scenario(seeds)
    await seeds.forget_rules()

    skipped = await observed_scenario(seeds)

    assert [step for step, _ in skipped] == [step for step, _ in written]
    for (step, expected), (_, actual) in zip(written, skipped, strict=True):
        assert actual == expected, step
    assert {state for _, users in skipped for _, nodes in users for _, state, *_ in nodes} >= {
        "applied",
        "not_applied",
    }
