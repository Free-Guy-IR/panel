import asyncio
from collections.abc import Iterable

from fastapi import status
from sqlalchemy import delete, func, select, update

from app.db.models import Group, Node
from app.fork.crud import speed_rules as rules_crud
from app.fork.models.speed import CapState, PerNodeCapStatus, UserSpeedAssignment, user_speed_nodes
from app.fork.models.speed_rules import (
    FANOUT_ROW_ID,
    SpeedFanout,
    SpeedRule,
    SpeedRuleMember,
    UserSpeedGroupCap,
    speed_rule_groups,
    speed_rule_nodes,
)
from tests.api import TestSession, client
from tests.api.helpers import auth_headers, create_admin, create_user, delete_admin, unique_name
from tests.fork.speed_helpers import assign, commit_revision, create_level, seed_group, seed_nodes

RULES_PATH = "/api/fork/speed-rules"
EVERY_DAY = ["sat", "sun", "mon", "tue", "wed", "thu", "fri"]
MISSING_ID = 987_654_331
RULE_NOT_FOUND = "Speed rule not found"
LEVEL_NOT_FOUND = "Speed level not found"
NAME_TAKEN = "A speed rule with this name already exists"
TOO_MANY_RULES = "At most 64 speed rules can exist"
LIST_DENIED = "Permission denied: listing speed rules needs nodes.read or users.read"
GROUPS_DENIED = "Permission denied: choosing groups for a speed rule needs groups.read_simple or groups.read"
GROUP_OUTSIDE_ACCESS = "Permission denied: a speed rule may only name groups this admin may manage"
ABSORB_DENIED = "Permission denied: moving personal levels onto a rule needs users.update for all users"


def rule_body(level_id: int, group_ids: Iterable[int], *, name=None, scope=None, schedule=None, enabled=None) -> dict:
    body = {"name": name or unique_name("rule"), "level_id": level_id, "group_ids": list(group_ids)}
    if scope is not None:
        body["scope"] = scope
    if schedule is not None:
        body["schedule"] = schedule
    if enabled is not None:
        body["enabled"] = enabled
    return body


def post_rule(token: str, body: dict):
    return client.post(RULES_PATH, headers=auth_headers(token), json=body)


def put_rule(token: str, rule_id: int, body: dict):
    return client.put(f"{RULES_PATH}/{rule_id}", headers=auth_headers(token), json=body)


def remove_rule(token: str, rule_id: int):
    return client.delete(f"{RULES_PATH}/{rule_id}", headers=auth_headers(token))


def get_rule(token: str, rule_id: int):
    return client.get(f"{RULES_PATH}/{rule_id}", headers=auth_headers(token))


def list_rules(token: str):
    return client.get(RULES_PATH, headers=auth_headers(token))


def absorb(token: str, rule_id: int, dry_run):
    return client.post(f"{RULES_PATH}/{rule_id}/absorb", headers=auth_headers(token), json={"dry_run": dry_run})


def listed(token: str) -> dict[int, dict]:
    response = list_rules(token)
    assert response.status_code == status.HTTP_200_OK, response.text
    return {rule["id"]: rule for rule in response.json()["rules"]}


def _role(permissions: dict, allowed_group_ids: list[int] | None) -> dict:
    return {
        "name": unique_name("rule_role"),
        "permissions": permissions,
        "limits": {},
        "features": {"can_use_reset_strategy": True, "can_use_next_plan": True},
        "access": {"require_template": False, "allowed_template_ids": None, "allowed_group_ids": allowed_group_ids},
        "hwid": {"mode": "use_global", "enabled": True, "forced": False},
    }


class LimitedAdmin:
    def __init__(self, access_token: str, permissions: dict, allowed_group_ids: list[int] | None = None):
        self.access_token = access_token
        created = client.post(
            "/api/admin-role", headers=auth_headers(access_token), json=_role(permissions, allowed_group_ids)
        )
        assert created.status_code == status.HTTP_201_CREATED, created.text
        self.role_id = created.json()["id"]
        self.admin = create_admin(access_token, role_id=self.role_id)
        signed_in = client.post(
            "/api/admin/token",
            data={"username": self.admin["username"], "password": self.admin["password"], "grant_type": "password"},
        )
        assert signed_in.status_code == status.HTTP_200_OK, signed_in.text
        self.token = signed_in.json()["access_token"]

    def close(self) -> None:
        delete_admin(self.access_token, self.admin["username"])
        client.delete(f"/api/admin-role/{self.role_id}", headers=auth_headers(self.access_token))


def _run(coroutine):
    return asyncio.run(coroutine)


async def _stored_rule(rule_id: int) -> SpeedRule | None:
    async with TestSession() as db:
        return await db.get(SpeedRule, rule_id)


def stored_rule(rule_id: int) -> SpeedRule | None:
    return _run(_stored_rule(rule_id))


async def _scalars(statement) -> list:
    async with TestSession() as db:
        return list((await db.execute(statement)).scalars().all())


async def _pairs(statement) -> dict:
    async with TestSession() as db:
        return dict((await db.execute(statement)).all())


def members(rule_id: int) -> set[int]:
    return set(_run(_scalars(select(SpeedRuleMember.user_id).where(SpeedRuleMember.rule_id == rule_id))))


def rule_groups(rule_id: int) -> set[int]:
    return set(_run(_scalars(select(speed_rule_groups.c.group_id).where(speed_rule_groups.c.rule_id == rule_id))))


def rule_nodes(rule_id: int) -> set[int]:
    return set(_run(_scalars(select(speed_rule_nodes.c.node_id).where(speed_rule_nodes.c.rule_id == rule_id))))


def group_caps(user_ids: Iterable[int]) -> dict[int, int]:
    statement = select(UserSpeedGroupCap.user_id, UserSpeedGroupCap.cap_revision).where(
        UserSpeedGroupCap.user_id.in_(list(user_ids))
    )
    return _run(_pairs(statement))


def personal_revisions(user_ids: Iterable[int]) -> dict[int, int]:
    statement = select(UserSpeedAssignment.user_id, UserSpeedAssignment.cap_revision).where(
        UserSpeedAssignment.user_id.in_(list(user_ids))
    )
    return _run(_pairs(statement))


def rule_count() -> int:
    return _run(_scalars(select(func.count()).select_from(SpeedRule)))[0]


async def _marker() -> int:
    async with TestSession() as db:
        return await rules_crud.read_fanout(db)


def marker() -> int:
    return _run(_marker())


async def _lower_marker(value: int) -> None:
    async with TestSession() as db:
        await db.execute(
            update(SpeedFanout)
            .where(SpeedFanout.id == FANOUT_ROW_ID, SpeedFanout.revision > value)
            .values(revision=value)
        )
        await db.commit()


def settle_marker() -> int:
    current = commit_revision()
    _run(_lower_marker(current))
    return current


async def _status_rows(node_ids: Iterable[int], user_ids: Iterable[int]) -> dict[tuple[int, int], PerNodeCapStatus]:
    async with TestSession() as db:
        rows = await db.execute(
            select(PerNodeCapStatus).where(
                PerNodeCapStatus.node_id.in_(list(node_ids)), PerNodeCapStatus.user_id.in_(list(user_ids))
            )
        )
        return {(row.node_id, row.user_id): row for row in rows.scalars()}


def status_rows(node_ids: Iterable[int], user_ids: Iterable[int]) -> dict[tuple[int, int], PerNodeCapStatus]:
    return _run(_status_rows(node_ids, user_ids))


async def _seed_applied(node_id: int, user_ids: Iterable[int], revision: int) -> None:
    async with TestSession() as db:
        db.add_all(
            PerNodeCapStatus(
                node_id=node_id,
                user_id=user_id,
                state=CapState.applied,
                revision=revision,
                confirmed_revision=revision,
            )
            for user_id in user_ids
        )
        await db.commit()


def seed_applied(node_id: int, user_ids: Iterable[int], revision: int) -> None:
    _run(_seed_applied(node_id, user_ids, revision))


async def _purge(rule_ids: set[int], level_ids: list[int], group_ids: list[int]) -> None:
    async with TestSession() as db:
        if level_ids:
            rule_ids |= set(
                (await db.execute(select(SpeedRule.id).where(SpeedRule.level_id.in_(level_ids)))).scalars().all()
            )
        if group_ids:
            rule_ids |= set(
                (
                    await db.execute(
                        select(speed_rule_groups.c.rule_id).where(speed_rule_groups.c.group_id.in_(group_ids))
                    )
                )
                .scalars()
                .all()
            )
        if not rule_ids:
            return
        chosen = sorted(rule_ids)
        users = set(
            (await db.execute(select(SpeedRuleMember.user_id).where(SpeedRuleMember.rule_id.in_(chosen))))
            .scalars()
            .all()
        )
        await db.execute(delete(SpeedRuleMember).where(SpeedRuleMember.rule_id.in_(chosen)))
        await db.execute(delete(speed_rule_groups).where(speed_rule_groups.c.rule_id.in_(chosen)))
        await db.execute(delete(speed_rule_nodes).where(speed_rule_nodes.c.rule_id.in_(chosen)))
        await db.execute(delete(SpeedRule).where(SpeedRule.id.in_(chosen)))
        if users:
            still = select(SpeedRuleMember.user_id)
            await db.execute(
                delete(UserSpeedGroupCap).where(
                    UserSpeedGroupCap.user_id.in_(sorted(users)), UserSpeedGroupCap.user_id.not_in(still)
                )
            )
        await db.commit()


async def _drop_nodes(node_ids: list[int]) -> None:
    async with TestSession() as db:
        await db.execute(delete(PerNodeCapStatus).where(PerNodeCapStatus.node_id.in_(node_ids)))
        await db.execute(delete(speed_rule_nodes).where(speed_rule_nodes.c.node_id.in_(node_ids)))
        await db.execute(delete(user_speed_nodes).where(user_speed_nodes.c.node_id.in_(node_ids)))
        await db.execute(delete(Node).where(Node.id.in_(node_ids)))
        await db.commit()


async def _drop_groups(group_ids: list[int]) -> None:
    async with TestSession() as db:
        await db.execute(delete(speed_rule_groups).where(speed_rule_groups.c.group_id.in_(group_ids)))
        for group in (await db.execute(select(Group).where(Group.id.in_(group_ids)))).scalars().all():
            await db.delete(group)
        await db.commit()


def drop_nodes(node_ids: Iterable[int]) -> None:
    chosen = list(node_ids)
    if chosen:
        _run(_drop_nodes(chosen))


def drop_groups(group_ids: Iterable[int]) -> None:
    chosen = list(group_ids)
    if chosen:
        _run(_drop_groups(chosen))


class RuleWorld:
    def __init__(self, access_token: str):
        self.token = access_token
        self.rule_ids: set[int] = set()
        self.level_ids: list[int] = []
        self.group_ids: list[int] = []
        self.group_names: dict[int, str] = {}
        self.users: list[dict] = []
        self.node_ids: list[int] = []

    def level(self, down_mbps: int = 10, up_mbps: int | None = None) -> dict:
        level = create_level(self.token, down_mbps=down_mbps, up_mbps=up_mbps)
        self.level_ids.append(level["id"])
        return level

    def group(self) -> int:
        name = unique_name("rulegrp")
        group_id = _run(seed_group(name))
        self.group_ids.append(group_id)
        self.group_names[group_id] = name
        return group_id

    def user(self, *group_ids: int) -> dict:
        user = create_user(self.token, group_ids=list(group_ids) or None)
        self.users.append(user)
        return user

    def node(self) -> int:
        node_id = _run(seed_nodes(1))[0]
        self.node_ids.append(node_id)
        return node_id

    def rule(self, level_id: int, group_ids: Iterable[int], **fields) -> dict:
        response = post_rule(self.token, rule_body(level_id, group_ids, **fields))
        assert response.status_code == status.HTTP_201_CREATED, response.text
        rule = response.json()
        self.rule_ids.add(rule["id"])
        return rule

    def keep(self, response) -> None:
        if response.status_code == status.HTTP_201_CREATED:
            self.rule_ids.add(response.json()["id"])

    def close(self) -> None:
        _run(_purge(set(self.rule_ids), list(self.level_ids), list(self.group_ids)))
        for user in self.users:
            assign(self.token, user["username"], None)
            client.delete(f"/api/user/{user['username']}", headers=auth_headers(self.token))
        drop_nodes(self.node_ids)
        drop_groups(self.group_ids)
        for level_id in self.level_ids:
            client.delete(f"/api/fork/speed-levels/{level_id}", headers=auth_headers(self.token))
