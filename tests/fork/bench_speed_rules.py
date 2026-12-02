import json
import os
import statistics
import time

import pytest
from sqlalchemy import delete, insert, select

from app.db.models import User, users_groups_association
from app.fork.crud import speed as speed_crud, speed_rules as rules_crud
from app.fork.models.speed_rules import SpeedRuleMember, UserSpeedGroupCap
from app.fork.operation import speed_push
from tests.api import DATABASE_URL, TestSession
from tests.api.helpers import unique_name
from tests.fork.speed_helpers import (
    RuleWorld,
    SpeedNode,
    bump_counter,
    local_instant,
    rule_draft,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("SPEED_RULES_BENCH") != "1", reason="benchmark, run with SPEED_RULES_BENCH=1"
)

MEMBERS = int(os.environ.get("SPEED_RULES_BENCH_MEMBERS", "50000"))
GROUPS = 5
NODES = 3
QUIET_CHECKS = 5
DIFF_BOUND_SECONDS = 1.0
CHUNK = 5000
BEFORE = local_instant(2026, 12, 2, 7, 59)
OPENING = local_instant(2026, 12, 2, 8, 0)


class Timings:
    def __init__(self) -> None:
        self.values: dict[str, float] = {}

    async def measure(self, name: str, step):
        started = time.perf_counter()
        result = await step()
        self.values[name] = round(time.perf_counter() - started, 4)
        print(f"bench {name}: {self.values[name]:.4f}s")
        return result

    def report(self) -> None:
        engine = DATABASE_URL.split("://", 1)[0]
        line = json.dumps({"engine": engine, "members": MEMBERS, "groups": GROUPS, "nodes": NODES, **self.values})
        print(f"bench summary: {line}")
        target = os.environ.get("SPEED_RULES_BENCH_OUT")
        if target:
            with open(target, "a") as out:
                out.write(line + "\n")


async def _seed_members(prefix: str, group_ids: list[int]) -> list[int]:
    async with TestSession() as db:
        for start in range(0, MEMBERS, CHUNK):
            await db.execute(
                insert(User),
                [{"username": f"{prefix}{index}", "proxy_settings": {}} for index in range(start, start + CHUNK)],
            )
        await db.commit()
        user_ids = list(
            (await db.execute(select(User.id).where(User.username.like(f"{prefix}%")).order_by(User.id))).scalars()
        )
        for start in range(0, len(user_ids), CHUNK):
            await db.execute(
                insert(users_groups_association),
                [
                    {"user_id": user_id, "groups_id": group_ids[index % len(group_ids)]}
                    for index, user_id in enumerate(user_ids[start : start + CHUNK], start=start)
                ],
            )
        await db.commit()
    return user_ids


async def _forget_members(user_ids: list[int]) -> None:
    async with TestSession() as db:
        for start in range(0, len(user_ids), speed_crud.IN_CHUNK):
            chunk = user_ids[start : start + speed_crud.IN_CHUNK]
            for table in (SpeedRuleMember.__table__, UserSpeedGroupCap.__table__, users_groups_association):
                await db.execute(delete(table).where(table.c.user_id.in_(chunk)))
            await db.execute(delete(User).where(User.id.in_(chunk)))
        await db.commit()


@pytest.fixture
async def scale(fleet):
    world = RuleWorld(fleet)
    await bump_counter()
    group_ids = [await world.group() for _ in range(GROUPS)]
    user_ids = await _seed_members(unique_name("bench"), group_ids)
    yield world, group_ids, user_ids
    await world.close()
    await _forget_members(user_ids)


async def _quiet_check() -> rules_crud.RefreshSummary:
    return await rules_crud.refresh(BEFORE)


async def _full_diff() -> tuple[int, int]:
    async with TestSession() as db:
        added = (await db.execute(rules_crud._missing_pairs().distinct())).all()
        removed = (await db.execute(rules_crud._stale_pairs())).all()
    return len(added), len(removed)


async def test_bench_membership_diff_boundary_transaction_and_steady_round(scale):
    world, group_ids, user_ids = scale
    timings = Timings()
    node_ids = await world.nodes(NODES)
    world.fleet.install({node_id: SpeedNode() for node_id in node_ids})
    level = await world.level(20)
    rule_id = await timings.measure(
        "rule_create_materializes_members",
        lambda: world.rule(rule_draft(level.id, group_ids, window=("08:00", "01:00")), BEFORE),
    )
    await timings.measure("first_round_snapshots", speed_push.run_speed_reconcile)

    quiet = []
    for _ in range(QUIET_CHECKS):
        started = time.perf_counter()
        summary = await _quiet_check()
        quiet.append(time.perf_counter() - started)
        assert summary.revision is None
    timings.values["quiet_check_median"] = round(statistics.median(quiet), 4)
    timings.values["quiet_check_max"] = round(max(quiet), 4)
    print(f"bench quiet checks: {[round(value, 4) for value in quiet]}")
    assert await timings.measure("full_diff_queries", _full_diff) == (0, 0)

    boundary = await timings.measure("boundary_refresh", lambda: rules_crud.refresh(OPENING))
    assert boundary.toggled_rule_ids == (rule_id,)
    assert boundary.users_restamped == MEMBERS
    await timings.measure("boundary_delivery_round", speed_push.run_speed_reconcile)
    await timings.measure("steady_round", speed_push.run_speed_reconcile)

    async with TestSession() as db:
        await db.execute(delete(users_groups_association).where(users_groups_association.c.user_id == user_ids[0]))
        await db.commit()
    left = await timings.measure("one_leaver_refresh", lambda: rules_crud.refresh(OPENING))
    assert (left.pairs_removed, left.users_released) == (1, 1)

    timings.report()
    assert max(quiet) < DIFF_BOUND_SECONDS
