import logging

import pytest
from sqlalchemy import select

from app.db.models import User
from app.fork.crud import speed_rules as rules_crud
from app.fork.operation import speed_push
from tests.api import TestSession
from tests.fork.speed_helpers import (
    RuleWorld,
    SpeedNode,
    bump_counter,
    leave_group,
    local_instant,
    rule_draft,
)

BEFORE = local_instant(2026, 12, 2, 7, 59)
OPENING = local_instant(2026, 12, 2, 8, 0)


@pytest.fixture
async def world(fleet):
    holder = RuleWorld(fleet)
    await bump_counter()
    yield holder
    await holder.close()


class Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


async def _usernames(user_ids) -> list[str]:
    async with TestSession() as db:
        return list((await db.execute(select(User.username).where(User.id.in_(list(user_ids))))).scalars())


async def test_transition_and_membership_lines_carry_ids_counts_revisions_and_boundary_times_only(world):
    group = await world.group()
    members = await world.users(3, group)
    (node_id,) = await world.nodes(1)
    world.fleet.install({node_id: SpeedNode()})
    level = await world.level(20)
    rule_id = await world.rule(rule_draft(level.id, [group], window=("08:00", "01:00")), BEFORE)
    lines = Lines()
    logger = rules_crud.logger
    previous = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(lines)
    try:
        switched = await rules_crud.refresh(OPENING)
        await speed_push.run_speed_reconcile()
        joined = await world.users(2, group)
        changed = await rules_crud.refresh(OPENING)
        await leave_group(group, [members[0]])
        left = await rules_crud.refresh(OPENING)
    finally:
        logger.removeHandler(lines)
        logger.setLevel(previous)

    messages = [record.getMessage() for record in lines.records]
    transition = (
        f"speed rules switched at revision {switched.revision}: rule {rule_id} on at 2026-12-02T04:30:00+00:00 "
        f"(2026-12-02T08:00:00+03:30 Asia/Tehran); 3 members restamped, fan-out raised to {switched.revision}"
    )
    joined_line = (
        f"speed rule membership changed at revision {changed.revision}: 2 pairs added, 0 removed, "
        "2 users stamped, 0 released; fan-out not raised"
    )
    left_line = (
        f"speed rule membership changed at revision {left.revision}: 0 pairs added, 1 removed, "
        "0 users stamped, 1 released; fan-out not raised"
    )
    assert [message for message in messages if message.startswith("speed rules switched")] == [transition]
    assert [message for message in messages if message.startswith("speed rule membership")] == [joined_line, left_line]
    hidden = [*await _usernames([*members, *joined]), "node.invalid"]
    assert not [message for message in messages if any(text in message for text in hidden)]
