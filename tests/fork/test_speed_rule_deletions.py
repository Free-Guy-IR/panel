import pytest
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.db import base
from app.db.crud import group as group_crud, node as node_crud, user as user_crud
from app.db.models import Group, Node, User, users_groups_association
from app.fork.crud import speed as speed_crud, speed_rules as rules_crud
from app.fork.models.speed import PerNodeCapStatus, SpeedLevel
from app.fork.models.speed_rules import SpeedRuleMember, UserSpeedGroupCap
from app.fork.operation import speed_push
from tests.a1_bridge_harness import get_db_for
from tests.api import TestSession
from tests.fork.speed_helpers import (
    MBIT,
    RuleWorld,
    SpeedNode,
    bump_counter,
    group_cap_revisions,
    join_group,
    local_instant,
    read_counter,
    rule_draft,
    rule_member_ids,
    use_speed_db,
)

NOW = local_instant(2026, 12, 2, 12, 0)


@pytest.fixture
async def world(fleet):
    holder = RuleWorld(fleet)
    await bump_counter()
    yield holder
    await holder.close()


async def test_an_upstream_group_delete_releases_its_members_within_one_refresh(world):
    doomed, other = await world.group(), await world.group()
    released = await world.users(2, doomed)
    (kept,) = await world.users(1, doomed)
    await join_group(other, [kept])
    (node_id,) = await world.nodes(1)
    node = SpeedNode()
    world.fleet.install({node_id: node})
    fast, slow = await world.level(40), await world.level(15)
    doomed_rule = await world.rule(rule_draft(slow.id, [doomed]), NOW)
    await world.rule(rule_draft(fast.id, [other]), NOW)
    await speed_push.run_speed_reconcile()
    assert all(node.model.enforced().get(str(user_id)) == (15 * MBIT, 0) for user_id in [*released, kept])
    before = await read_counter()

    async with TestSession() as db:
        await group_crud.remove_groups(db, [doomed])
    world.group_ids.remove(doomed)
    summary = await rules_crud.refresh(NOW)
    await speed_push.run_speed_reconcile()

    assert await read_counter() == before + 1 == summary.revision
    assert (summary.pairs_removed, summary.users_released, summary.users_restamped) == (3, 2, 1)
    assert await rule_member_ids(doomed_rule) == set()
    assert await group_cap_revisions([*released, kept]) == {kept: summary.revision}
    enforced = node.model.enforced()
    assert {str(user_id) for user_id in released}.isdisjoint(enforced)
    assert enforced[str(kept)] == (40 * MBIT, 0)


async def test_an_upstream_node_delete_leaves_a_limited_rule_applying_on_no_server_never_on_all(world):
    group = await world.group()
    members = await world.users(2, group)
    chosen, spare, other = await world.nodes(3)
    nodes = {chosen: SpeedNode(), spare: SpeedNode(), other: SpeedNode()}
    world.fleet.install(nodes)
    level = await world.level(25)
    rule_id = await world.rule(rule_draft(level.id, [group], nodes=[chosen, spare]), NOW)
    await speed_push.run_speed_reconcile()
    assert all(str(user_id) in nodes[spare].model.enforced() for user_id in members)
    assert not any(str(user_id) in nodes[other].model.enforced() for user_id in members)
    before = await read_counter()

    for node_id in (chosen, spare):
        async with TestSession() as db:
            await node_crud.remove_node(db, await db.get(Node, node_id))

    async with TestSession() as db:
        (view,) = await rules_crud.rule_views(db, now=NOW, inbounds=[], rule_ids=[rule_id])
        states = await speed_crud.rule_states(db)
        _revision, entries = await speed_crud.speed_snapshot(db, other)
    assert view.node_ids == ()
    assert rules_crud.RuleWarning(rules_crud.NO_SERVERS) in view.warnings
    assert states[rule_id].nodes == frozenset()
    assert not states[rule_id].covers(other)
    assert {str(user_id) for user_id in members}.isdisjoint(entry.email for entry in entries)
    assert (await rules_crud.refresh(NOW)).revision is None
    assert await read_counter() == before


def _engine(foreign_keys: bool):
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _pragmas(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")
        cursor.close()

    return engine


@pytest.fixture(params=[False, True], ids=["fk-off", "fk-on"])
async def isolated(request, monkeypatch):
    engine = _engine(request.param)
    async with engine.begin() as conn:
        await conn.run_sync(base.Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(speed_push, "_state", speed_push.DeliveryState())
    use_speed_db(monkeypatch, get_db_for(factory), engine)
    yield factory
    await engine.dispose()


async def test_a_user_delete_leaves_no_rule_rows_and_the_next_snapshot_omits_the_email(isolated):
    from app.db.base import begin_immediate_if_sqlite

    async with isolated() as db:
        group = Group(name="ruled", inbounds=[])
        level = SpeedLevel(name="twenty", down_mbps=20)
        node = Node(
            name="far",
            address="node.invalid",
            port=62050,
            api_port=62051,
            server_ca="unused",
            api_key=None,
            core_config_id=None,
        )
        doomed = User(username="doomed", proxy_settings={})
        kept = User(username="kept", proxy_settings={})
        db.add_all([group, level, node, doomed, kept])
        await db.flush()
        await db.execute(
            users_groups_association.insert(),
            [{"user_id": doomed.id, "groups_id": group.id}, {"user_id": kept.id, "groups_id": group.id}],
        )
        await db.commit()
        ids = (group.id, level.id, node.id, doomed.id, kept.id)
    group_id, level_id, node_id, doomed_id, kept_id = ids
    async with isolated() as db:
        await begin_immediate_if_sqlite(db)
        rule = await rules_crud.create_rule(db, rule_draft(level_id, [group_id]), NOW)
        await db.commit()
        rule_id = rule.id
        db.add(PerNodeCapStatus(node_id=node_id, user_id=doomed_id, state="applied", revision=1))
        await db.commit()

    async with isolated() as db:
        await user_crud.remove_user(db, await user_crud.get_user_by_id(db, doomed_id))

    async with isolated() as db:
        left = {
            model.__tablename__: (
                await db.execute(select(func.count()).select_from(model).where(model.user_id == doomed_id))
            ).scalar_one()
            for model in (SpeedRuleMember, UserSpeedGroupCap, PerNodeCapStatus)
        }
        counter = await speed_crud.read_commit_revision(db)
    assert left == {"fork_speed_rule_member": 0, "fork_user_speed_group_cap": 0, "fork_node_cap_status": 0}

    summary = await rules_crud.refresh(NOW)

    async with isolated() as db:
        assert await speed_crud.read_commit_revision(db) == counter
        members = set(
            (await db.execute(select(SpeedRuleMember.user_id).where(SpeedRuleMember.rule_id == rule_id))).scalars()
        )
        _revision, entries = await speed_crud.speed_snapshot(db, node_id)
    assert summary.revision is None
    assert members == {kept_id}
    assert {entry.email for entry in entries} == {str(kept_id)}
