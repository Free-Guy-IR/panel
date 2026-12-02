import asyncio
import time

from fastapi import status
from PasarGuardNodeBridge import Health, NodeAPIError
from PasarGuardNodeBridge.common import service_pb2
from sqlalchemy import select

from app.db.models import Node, NodeStatus, User
from app.models.proxy import ProxyTable
from tests.api import TestSession, client
from tests.api.helpers import auth_headers, unique_name
from tests.fork import speed_contract


def create_level(access_token: str, *, name: str | None = None, down_mbps: int = 10, up_mbps: int | None = None):
    body = {"name": name or unique_name("lvl"), "down_mbps": down_mbps, "up_mbps": up_mbps}
    response = client.post("/api/fork/speed-levels", headers=auth_headers(access_token), json=body)
    assert response.status_code == status.HTTP_201_CREATED, response.text
    return response.json()


def delete_level(access_token: str, level_id: int) -> None:
    client.delete(f"/api/fork/speed-levels/{level_id}", headers=auth_headers(access_token))


def assign(access_token: str, username: str, level_id: int | None):
    return client.put(
        f"/api/fork/users/{username}/speed-level",
        headers=auth_headers(access_token),
        json={"level_id": level_id},
    )


def user_speed(access_token: str, username: str):
    response = client.get(f"/api/fork/users/{username}/speed", headers=auth_headers(access_token))
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()


def commit_revision() -> int:
    from app.fork.crud.speed import read_commit_revision

    async def _read():
        async with TestSession() as db:
            return await read_commit_revision(db)

    return asyncio.run(_read())


def wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def use_speed_db(monkeypatch, get_db, engine) -> None:
    from app.fork.operation import speed_push
    from app.jobs import record_usages

    monkeypatch.setattr(speed_push, "GetDB", get_db)
    monkeypatch.setattr(record_usages, "engine", engine)


async def seed_users(count: int) -> list[int]:
    async with TestSession() as db:
        users = [User(username=unique_name("spd"), proxy_settings=ProxyTable().dict(no_obj=True)) for _ in range(count)]
        db.add_all(users)
        await db.commit()
        return [user.id for user in users]


async def seed_nodes(count: int) -> list[int]:
    async with TestSession() as db:
        nodes = [
            Node(
                name=unique_name("spdnode"),
                address="node.invalid",
                port=62050,
                api_port=62051,
                server_ca="unused",
                api_key=None,
                core_config_id=None,
                status=NodeStatus.connected,
            )
            for _ in range(count)
        ]
        db.add_all(nodes)
        await db.commit()
        return [node.id for node in nodes]


async def drop_rows(model, ids) -> None:
    async with TestSession() as db:
        for row in (await db.execute(select(model).where(model.id.in_(list(ids))))).scalars().all():
            await db.delete(row)
        await db.commit()


SPEED_MESSAGES = ("SpeedEntry", "SetUserSpeedsRequest", "SpeedRejection", "SetUserSpeedsResponse")


def use_contract_messages(monkeypatch) -> None:
    if all(hasattr(service_pb2, name) for name in SPEED_MESSAGES) and (
        "inbound_tags" in service_pb2.SpeedEntry.DESCRIPTOR.fields_by_name
    ):
        return
    for name in SPEED_MESSAGES:
        monkeypatch.setattr(service_pb2, name, getattr(speed_contract, name), raising=False)


def _five(entry) -> tuple[str, int, int, int, tuple[str, ...]]:
    email, down, up, revision, *rest = entry
    return email, down, up, revision, tuple(sorted(rest[0])) if rest else ()


class NodeModel:
    def __init__(self, floor: int = 0):
        self.caps: dict[str, tuple[int, int, int, tuple[str, ...]]] = {}
        self.floor = floor

    def enforcing(self, email: str) -> tuple[int, int, tuple[str, ...]]:
        held = self.caps.get(email)
        return (held[0], held[1], held[3]) if held is not None else (0, 0, ())

    def _stale(self, entries) -> list[str]:
        return [email for email, down, up, _, tags in entries if self.enforcing(email) != (down, up, tags)]

    def diff(self, entries) -> list[str]:
        entries = [_five(entry) for entry in entries]
        for email, down, up, revision, tags in entries:
            held = self.caps.get(email)
            if revision <= max(self.floor, held[2] if held else 0):
                continue
            self.caps[email] = (down, up, revision, tags)
        return self._stale(entries)

    def replace_all(self, entries, snapshot_revision: int) -> list[str]:
        entries = [_five(entry) for entry in entries]
        if snapshot_revision < self.floor:
            return self._stale(entries)
        listed = {entry[0] for entry in entries}
        for email in [
            email for email, held in self.caps.items() if email not in listed and held[2] <= snapshot_revision
        ]:
            del self.caps[email]
        for email, down, up, revision, tags in entries:
            held = self.caps.get(email)
            if held is None or held[2] <= snapshot_revision or revision > held[2]:
                self.caps[email] = (down, up, max(revision, snapshot_revision), tags)
        self.floor = snapshot_revision
        for email in [email for email, held in self.caps.items() if held[:2] == (0, 0) and held[2] <= self.floor]:
            del self.caps[email]
        return self._stale(entries)

    def high_water(self) -> int:
        return max([self.floor, *(held[2] for held in self.caps.values())])

    def capped(self, email: str) -> bool:
        held = self.caps.get(email)
        return held is not None and (held[0] > 0 or held[1] > 0)

    def enforced(self) -> dict[str, tuple[int, int]]:
        return {email: held[:2] for email, held in self.caps.items() if held[:2] != (0, 0)}

    def scoped(self) -> dict[str, tuple[int, int, tuple[str, ...]]]:
        return {email: (held[0], held[1], held[3]) for email, held in self.caps.items() if held[:2] != (0, 0)}


class SpeedNode:
    def __init__(
        self, *, supported: bool = True, rejected: dict[str, str] | None = None, model: NodeModel | None = None
    ):
        self.supported = supported
        self.rejected = dict(rejected or {})
        self.error: NodeAPIError | None = None
        self.lose_responses = 0
        self.answer_nothing = 0
        self.health = Health.HEALTHY
        self.model = model or NodeModel()
        self.requests: list[tuple[list[tuple[str, int, int, int]], bool, int]] = []
        self.tags: list[dict[str, tuple[str, ...]]] = []

    async def get_health(self):
        return self.health

    async def set_user_speeds(self, request, timeout=None):
        if not self.supported:
            raise NodeAPIError(501, "Method not found: SetUserSpeeds")
        if self.error is not None:
            raise self.error
        entries = [(entry.email, entry.down_bps, entry.up_bps, entry.revision) for entry in request.entries]
        self.requests.append((entries, request.replace_all, request.snapshot_revision))
        tagged = [
            (entry.email, entry.down_bps, entry.up_bps, entry.revision, tuple(getattr(entry, "inbound_tags", ())))
            for entry in request.entries
        ]
        self.tags.append({email: tags for email, _, _, _, tags in tagged})
        if self.answer_nothing > 0:
            self.answer_nothing -= 1
            return None
        refused = {
            email: reason for email, reason in self.rejected.items() if any(entry[0] == email for entry in entries)
        }
        for email, _, _, revision in entries:
            if not email or revision == 0:
                refused.setdefault(email, "an entry needs an email and a revision above zero")
        applicable = [entry for entry in tagged if entry[0] not in refused]
        if request.replace_all:
            stale = self.model.replace_all(applicable, request.snapshot_revision)
        else:
            stale = self.model.diff(applicable)
        if self.lose_responses > 0:
            self.lose_responses -= 1
            raise NodeAPIError(-1, "Request timed out")
        return service_pb2.SetUserSpeedsResponse(
            rejected=[
                service_pb2.SpeedRejection(email=email, backend="xray", reason=reason)
                for email, reason in refused.items()
            ],
            high_water=self.model.high_water(),
            stale=stale,
        )

    def emails(self) -> list[str]:
        return [entry[0] for entries, _, _ in self.requests for entry in entries]


class OldBridgeNode:
    async def get_health(self):
        return Health.HEALTHY


async def seed_group(name: str | None = None) -> int:
    from app.db.models import Group

    async with TestSession() as db:
        group = Group(name=name or unique_name("spdgrp"), inbounds=[])
        db.add(group)
        await db.commit()
        return group.id


async def join_group(group_id: int, user_ids) -> None:
    from app.db.models import users_groups_association

    async with TestSession() as db:
        await db.execute(
            users_groups_association.insert(), [{"user_id": user_id, "groups_id": group_id} for user_id in user_ids]
        )
        await db.commit()


async def leave_group(group_id: int, user_ids) -> None:
    from app.db.models import users_groups_association

    async with TestSession() as db:
        await db.execute(
            users_groups_association.delete().where(
                users_groups_association.c.groups_id == group_id,
                users_groups_association.c.user_id.in_(list(user_ids)),
            )
        )
        await db.commit()


async def seed_rule(
    level_id: int,
    *,
    group_ids=(),
    node_ids=None,
    tags=None,
    active: bool = True,
    enabled: bool = True,
    name: str | None = None,
    **schedule,
) -> int:
    from app.fork.crud.speed import lock_commit_counter, next_commit_revision
    from app.fork.models.speed_rules import SpeedRule, speed_rule_groups, speed_rule_nodes

    async with TestSession() as db:
        await lock_commit_counter(db)
        revision = await next_commit_revision(db)
        rule = SpeedRule(
            name=name or unique_name("rule"),
            level_id=level_id,
            active=active,
            state_revision=revision,
            nodes_limited=node_ids is not None,
            inbound_tags=sorted(tags) if tags is not None else None,
            enabled=enabled,
            **schedule,
        )
        db.add(rule)
        await db.flush()
        if group_ids:
            await db.execute(
                speed_rule_groups.insert(), [{"rule_id": rule.id, "group_id": group_id} for group_id in group_ids]
            )
        if node_ids:
            await db.execute(
                speed_rule_nodes.insert(), [{"rule_id": rule.id, "node_id": node_id} for node_id in node_ids]
            )
        await db.commit()
        return rule.id


async def seed_members(rule_id: int, user_ids) -> int:
    from app.fork.crud.speed import lock_commit_counter, next_commit_revision
    from app.fork.models.speed import UserSpeedAssignment
    from app.fork.models.speed_rules import SpeedRuleMember, UserSpeedGroupCap

    async with TestSession() as db:
        await lock_commit_counter(db)
        revision = await next_commit_revision(db)
        user_ids = list(user_ids)
        db.add_all([SpeedRuleMember(user_id=user_id, rule_id=rule_id) for user_id in user_ids])
        personal = set(
            (
                await db.execute(select(UserSpeedAssignment.user_id).where(UserSpeedAssignment.user_id.in_(user_ids)))
            ).scalars()
        )
        for user_id in user_ids:
            if user_id in personal:
                continue
            held = await db.get(UserSpeedGroupCap, user_id)
            if held is None:
                db.add(UserSpeedGroupCap(user_id=user_id, cap_revision=revision))
            else:
                held.cap_revision = revision
        await db.commit()
        return revision


async def restamp_group_caps(user_ids) -> int:
    from sqlalchemy import update

    from app.fork.crud.speed import lock_commit_counter, next_commit_revision
    from app.fork.models.speed_rules import UserSpeedGroupCap

    async with TestSession() as db:
        await lock_commit_counter(db)
        revision = await next_commit_revision(db)
        await db.execute(
            update(UserSpeedGroupCap).where(UserSpeedGroupCap.user_id.in_(list(user_ids))).values(cap_revision=revision)
        )
        await db.commit()
        return revision


async def set_rule_flags(rule_id: int, **values) -> int:
    from sqlalchemy import update

    from app.fork.crud.speed import lock_commit_counter, next_commit_revision
    from app.fork.models.speed_rules import SpeedRule

    async with TestSession() as db:
        await lock_commit_counter(db)
        revision = await next_commit_revision(db)
        await db.execute(update(SpeedRule).where(SpeedRule.id == rule_id).values(state_revision=revision, **values))
        await db.commit()
        return revision


async def raise_marker(revision: int) -> None:
    from app.fork.crud.speed_rules import raise_fanout

    async with TestSession() as db:
        await raise_fanout(db, revision)
        await db.commit()


async def drop_rules(rule_ids) -> None:
    from sqlalchemy import delete

    from app.fork.models.speed_rules import (
        SpeedRule,
        SpeedRuleMember,
        UserSpeedGroupCap,
        speed_rule_groups,
        speed_rule_nodes,
    )

    rule_ids = list(rule_ids)
    if not rule_ids:
        return
    async with TestSession() as db:
        members = list(
            (await db.execute(select(SpeedRuleMember.user_id).where(SpeedRuleMember.rule_id.in_(rule_ids)))).scalars()
        )
        await db.execute(delete(SpeedRuleMember).where(SpeedRuleMember.rule_id.in_(rule_ids)))
        for start in range(0, len(members), 500):
            chunk = members[start : start + 500]
            await db.execute(delete(UserSpeedGroupCap).where(UserSpeedGroupCap.user_id.in_(chunk)))
        await db.execute(delete(speed_rule_groups).where(speed_rule_groups.c.rule_id.in_(rule_ids)))
        await db.execute(delete(speed_rule_nodes).where(speed_rule_nodes.c.rule_id.in_(rule_ids)))
        await db.execute(delete(SpeedRule).where(SpeedRule.id.in_(rule_ids)))
        await db.commit()


async def drop_groups(group_ids) -> None:
    from app.db.models import Group

    await drop_rows(Group, group_ids)


MBIT = 1_000_000
TEHRAN = "Asia/Tehran"


def local_instant(year: int, month: int, day: int, hour: int, minute: int, second: int = 0, zone: str = TEHRAN):
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    return datetime(year, month, day, hour, minute, second, tzinfo=ZoneInfo(zone)).astimezone(UTC)


def rule_draft(
    level_id: int,
    group_ids,
    *,
    name: str | None = None,
    nodes=None,
    tags=(),
    window: tuple[str, str] | None = None,
    days=None,
    zone: str = TEHRAN,
    enabled: bool = True,
):
    from app.fork.crud.speed import Scope
    from app.fork.crud.speed_rules import RuleDraft
    from app.fork.speed_schedule import ALWAYS, EVERY_DAY, WINDOW, days_to_mask, parse_hhmm

    mode, start, end = ALWAYS, None, None
    if window is not None:
        mode, start, end = WINDOW, parse_hhmm(window[0]), parse_hhmm(window[1])
    return RuleDraft(
        name=name or unique_name("rule"),
        level_id=level_id,
        group_ids=tuple(group_ids),
        scope=Scope(frozenset(nodes) if nodes is not None else None, tuple(sorted(tags))),
        schedule_mode=mode,
        window_start_minute=start,
        window_end_minute=end,
        days_mask=days_to_mask(days) if days else EVERY_DAY,
        timezone=zone,
        enabled=enabled,
    )


async def create_rule_row(draft, now) -> int:
    from app.db.base import begin_immediate_if_sqlite
    from app.fork.crud import speed_rules

    async with TestSession() as db:
        await begin_immediate_if_sqlite(db)
        rule = await speed_rules.create_rule(db, draft, now)
        await db.commit()
        return rule.id


async def update_rule_row(rule_id: int, draft, now) -> None:
    from app.db.base import begin_immediate_if_sqlite
    from app.fork.crud import speed_rules

    async with TestSession() as db:
        await begin_immediate_if_sqlite(db)
        await speed_rules.update_rule(db, rule_id, draft, now)
        await db.commit()


async def delete_rule_row(rule_id: int) -> None:
    from app.db.base import begin_immediate_if_sqlite
    from app.fork.crud import speed_rules

    async with TestSession() as db:
        await begin_immediate_if_sqlite(db)
        await speed_rules.delete_rule(db, rule_id)
        await db.commit()


async def absorb_into_rule(rule_id: int, *, dry_run: bool, now):
    from app.db.base import begin_immediate_if_sqlite
    from app.fork.crud import speed_rules

    async with TestSession() as db:
        await begin_immediate_if_sqlite(db)
        outcome = await speed_rules.absorb_personal(db, rule_id, dry_run=dry_run, now=now)
        await db.commit()
        return outcome


async def read_rule(rule_id: int):
    from app.fork.models.speed_rules import SpeedRule

    async with TestSession() as db:
        return (await db.execute(select(SpeedRule).where(SpeedRule.id == rule_id))).scalar_one_or_none()


async def rule_member_ids(rule_id: int) -> set[int]:
    from app.fork.models.speed_rules import SpeedRuleMember

    async with TestSession() as db:
        rows = await db.execute(select(SpeedRuleMember.user_id).where(SpeedRuleMember.rule_id == rule_id))
        return set(rows.scalars().all())


async def group_cap_revisions(user_ids) -> dict[int, int]:
    from app.fork.models.speed_rules import UserSpeedGroupCap

    async with TestSession() as db:
        rows = await db.execute(
            select(UserSpeedGroupCap.user_id, UserSpeedGroupCap.cap_revision).where(
                UserSpeedGroupCap.user_id.in_(list(user_ids))
            )
        )
        return dict(rows.all())


async def bump_counter() -> int:
    from app.fork.crud.speed import lock_commit_counter, next_commit_revision

    async with TestSession() as db:
        await lock_commit_counter(db)
        revision = await next_commit_revision(db)
        await db.commit()
        return revision


async def read_counter() -> int:
    from app.fork.crud.speed import read_commit_revision

    async with TestSession() as db:
        return await read_commit_revision(db)


async def read_marker() -> int:
    from app.fork.crud.speed_rules import read_fanout

    async with TestSession() as db:
        return await read_fanout(db)


async def cap_status(node_ids, user_ids) -> dict:
    from app.fork.models.speed import PerNodeCapStatus

    async with TestSession() as db:
        rows = await db.execute(
            select(PerNodeCapStatus).where(
                PerNodeCapStatus.node_id.in_(list(node_ids)), PerNodeCapStatus.user_id.in_(list(user_ids))
            )
        )
        return {(row.node_id, row.user_id): row for row in rows.scalars()}


async def group_cap_applied(node_id: int, user_id: int) -> bool:
    from app.fork.crud.speed import rule_states
    from app.fork.models.speed import CapState, PerNodeCapStatus
    from app.fork.models.speed_rules import SpeedRuleMember, UserSpeedGroupCap

    async with TestSession() as db:
        states = await rule_states(db)
        revision = (
            await db.execute(select(UserSpeedGroupCap.cap_revision).where(UserSpeedGroupCap.user_id == user_id))
        ).scalar()
        rule_ids = (
            (await db.execute(select(SpeedRuleMember.rule_id).where(SpeedRuleMember.user_id == user_id)))
            .scalars()
            .all()
        )
        row = (
            await db.execute(
                select(PerNodeCapStatus).where(PerNodeCapStatus.node_id == node_id, PerNodeCapStatus.user_id == user_id)
            )
        ).scalar_one_or_none()
    if revision is None:
        return row is None
    covered = any(
        rule_id in states and states[rule_id].live and states[rule_id].covers(node_id) for rule_id in rule_ids
    )
    if covered:
        return row is not None and row.state != CapState.not_supported and row.confirmed_revision >= revision
    return row is None or row.confirmed_revision >= revision


class RuleWorld:
    def __init__(self, fleet):
        self.fleet = fleet
        self.rule_ids: list[int] = []
        self.group_ids: list[int] = []

    async def users(self, count: int, group_id: int | None = None) -> list[int]:
        ids = await seed_users(count)
        self.fleet.user_ids.extend(ids)
        if group_id is not None and ids:
            await join_group(group_id, ids)
        return ids

    async def nodes(self, count: int) -> list[int]:
        ids = await seed_nodes(count)
        self.fleet.node_ids.extend(ids)
        return ids

    async def level(self, down: int, up: int | None = None):
        from app.fork.crud.speed import add_level

        async with TestSession() as db:
            level = await add_level(db, unique_name("rw"), down, up)
            await db.commit()
        self.fleet.level_ids.append(level.id)
        return level

    async def group(self) -> int:
        group_id = await seed_group()
        self.group_ids.append(group_id)
        return group_id

    async def rule(self, draft, now) -> int:
        rule_id = await create_rule_row(draft, now)
        self.rule_ids.append(rule_id)
        return rule_id

    def track(self, rule_id: int) -> int:
        self.rule_ids.append(rule_id)
        return rule_id

    async def close(self) -> None:
        await drop_rules(self.rule_ids)
        await drop_groups(self.group_ids)
