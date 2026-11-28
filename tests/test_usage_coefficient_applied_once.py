from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.db.models import Admin
from app.fork.operation.node_snapshots import drain_node_usage
from app.jobs import record_usages
from tests.test_recorder_harness import (  # noqa: F401
    CountingNode,
    recorder_db_fixture,
    seed_users_and_nodes,
    usage_snapshot,
)


@pytest.mark.asyncio
async def test_coefficient_applies_once_across_drain_and_tick_paths(monkeypatch: pytest.MonkeyPatch, recorder_db):
    admin_id, user_ids, node_ids = await seed_users_and_nodes(recorder_db, user_count=1, node_count=2)
    user_id = user_ids[0]
    doubled = CountingNode(node_ids[0], {user_id: 1000}, coefficient=2.0)
    plain = CountingNode(node_ids[1], {user_id: 300}, coefficient=1.0)

    await drain_node_usage(doubled, node_ids[0])
    doubled.add(user_id, 50)
    monkeypatch.setattr(
        record_usages.node_manager,
        "get_healthy_nodes",
        AsyncMock(return_value=[(doubled.node_id, doubled), (plain.node_id, plain)]),
    )
    await record_usages._record_user_usages_impl()

    billed, charted = await usage_snapshot(recorder_db, [user_id])
    expected = 2 * 1000 + 2 * 50 + 300
    assert billed == {user_id: expected}
    assert charted == {user_id: expected}
    async with recorder_db() as session:
        admin_used = (await session.execute(select(Admin.used_traffic).where(Admin.id == admin_id))).scalar_one()
    assert admin_used == expected
    assert record_usages._retained_cohorts == []
