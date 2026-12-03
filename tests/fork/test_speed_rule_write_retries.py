import sqlite3
from contextlib import contextmanager

import pytest
from fastapi import status
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from app.fork.operation import speed_push
from tests.api import engine as test_engine
from tests.api.helpers import unique_name
from tests.fork.speed_helpers import assign, commit_revision
from tests.fork.speed_rule_helpers import (
    RuleWorld,
    absorb,
    group_caps,
    listed,
    members,
    personal_revisions,
    post_rule,
    put_rule,
    remove_rule,
    rule_body,
    stored_rule,
)

try:
    from pymysql.err import OperationalError as DriverOperationalError
except ImportError:

    class DriverOperationalError(Exception):
        pass


DEADLOCK = (1213, "Deadlock found when trying to get lock; try restarting transaction")
LOCK_WAIT = (1205, "Lock wait timeout exceeded; try restarting transaction")
SQLITE_LOCKED = "database is locked"
DENIED = (1142, "UPDATE command denied to user 'pasarguard'@'localhost' for table 'fork_speed_commit_counter'")
DATABASE_BUSY = "The database was busy; try again"
DATABASE_UNAVAILABLE = "Database temporarily unavailable"
COUNTER_BUMP = "UPDATE FORK_SPEED_COMMIT_COUNTER"


@pytest.fixture(autouse=True)
def no_push(monkeypatch):
    monkeypatch.setattr(speed_push, "schedule_push", lambda plans: None)


@pytest.fixture
def world(access_token):
    holder = RuleWorld(access_token)
    try:
        yield holder
    finally:
        holder.close()


def _driver_error(fault: tuple[int, str] | str) -> Exception:
    if isinstance(fault, str):
        return sqlite3.OperationalError(fault)
    return DriverOperationalError(*fault)


@contextmanager
def failing_bumps(fault: tuple[int, str] | str, failures: int):
    seen = {"bumps": 0, "failed": 0}

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        if not statement.lstrip().upper().startswith(COUNTER_BUMP):
            return
        seen["bumps"] += 1
        if seen["failed"] < failures:
            seen["failed"] += 1
            raise OperationalError(statement, parameters, _driver_error(fault))

    sync_engine = test_engine.sync_engine
    event.listen(sync_engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield seen
    finally:
        event.remove(sync_engine, "before_cursor_execute", before_cursor_execute)


@pytest.mark.parametrize(
    "fault", [DEADLOCK, LOCK_WAIT, SQLITE_LOCKED], ids=["deadlock 1213", "lock wait 1205", "sqlite locked"]
)
def test_a_deadlocked_create_is_redone_and_lands_once_with_one_counter_step(access_token, world, fault):
    level = world.level()
    group = world.group()
    member = world.user(group)
    name = unique_name("redone")
    before = commit_revision()

    with failing_bumps(fault, 1) as seen:
        created = post_rule(access_token, rule_body(level["id"], [group], name=name))

    world.keep(created)
    assert created.status_code == status.HTTP_201_CREATED, created.text
    assert seen == {"bumps": 2, "failed": 1}
    revision = commit_revision()
    assert revision == before + 1
    assert [rule["name"] for rule in listed(access_token).values()].count(name) == 1
    assert created.json()["state_revision"] == revision
    assert members(created.json()["id"]) == {member["id"]}
    assert group_caps([member["id"]]) == {member["id"]: revision}


def test_a_deadlocked_edit_is_redone_and_restamps_once(access_token, world):
    old = world.level(down_mbps=40)
    new = world.level(down_mbps=15)
    group = world.group()
    member = world.user(group)
    rule = world.rule(old["id"], [group])
    before = commit_revision()

    with failing_bumps(DEADLOCK, 1) as seen:
        edited = put_rule(access_token, rule["id"], rule_body(new["id"], [group], name=rule["name"]))

    assert edited.status_code == status.HTTP_200_OK, edited.text
    assert seen == {"bumps": 2, "failed": 1}
    revision = commit_revision()
    assert revision == before + 1
    assert (edited.json()["level"]["id"], edited.json()["state_revision"]) == (new["id"], revision)
    assert group_caps([member["id"]]) == {member["id"]: revision}


def test_a_deadlocked_delete_is_redone_and_releases_once(access_token, world):
    level = world.level()
    group = world.group()
    member = world.user(group)
    rule = world.rule(level["id"], [group])
    before = commit_revision()

    with failing_bumps(DEADLOCK, 1) as seen:
        deleted = remove_rule(access_token, rule["id"])

    assert (deleted.status_code, deleted.json()) == (status.HTTP_200_OK, {"id": rule["id"]})
    assert seen == {"bumps": 2, "failed": 1}
    assert commit_revision() == before + 1
    assert stored_rule(rule["id"]) is None
    assert group_caps([member["id"]]) == {}


def test_a_deadlocked_absorb_is_redone_and_moves_once(access_token, world):
    level = world.level(down_mbps=25)
    group = world.group()
    moved = world.user(group)
    assert assign(access_token, moved["username"], level["id"]).status_code == status.HTTP_200_OK
    rule = world.rule(level["id"], [group])
    before = commit_revision()

    with failing_bumps(DEADLOCK, 1) as seen:
        applied = absorb(access_token, rule["id"], False)

    assert applied.status_code == status.HTTP_200_OK, applied.text
    assert (applied.json()["matching"], applied.json()["moved"]) == (1, 1)
    assert seen == {"bumps": 2, "failed": 1}
    revision = commit_revision()
    assert revision == before + 1
    assert personal_revisions([moved["id"]]) == {}
    assert group_caps([moved["id"]]) == {moved["id"]: revision}


def test_a_write_that_keeps_deadlocking_answers_busy_and_leaves_nothing_behind(access_token, world):
    level = world.level()
    group = world.group()
    name = unique_name("busy")
    before = commit_revision()

    with failing_bumps(DEADLOCK, 3) as seen:
        refused = post_rule(access_token, rule_body(level["id"], [group], name=name))

    world.keep(refused)
    assert (refused.status_code, refused.json()["detail"]) == (status.HTTP_503_SERVICE_UNAVAILABLE, DATABASE_BUSY)
    assert seen == {"bumps": 3, "failed": 3}
    assert commit_revision() == before
    assert name not in [rule["name"] for rule in listed(access_token).values()]


def test_a_refused_statement_is_not_redone(access_token, world):
    level = world.level()
    group = world.group()
    before = commit_revision()

    with failing_bumps(DENIED, 1) as seen:
        refused = post_rule(access_token, rule_body(level["id"], [group]))

    world.keep(refused)
    assert seen == {"bumps": 1, "failed": 1}
    assert (refused.status_code, refused.json().get("detail")) == (
        status.HTTP_503_SERVICE_UNAVAILABLE,
        DATABASE_UNAVAILABLE,
    )
    assert commit_revision() == before
