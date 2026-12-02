import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import bindparam, delete, event, select, text, update
from sqlalchemy.exc import OperationalError

from app.db import base
from app.db.dialect import sql_family
from app.db.models import NodeUserUsage, User
from app.fork.jobs import cleanup_node_user_usages as job
from app.jobs import record_usages
from tests.api import GetTestDB, TestSession, engine as test_engine

try:
    from pymysql.err import OperationalError as DriverOperationalError
except ImportError:

    class DriverOperationalError(Exception):
        pass


DEADLOCK = (1213, "Deadlock found when trying to get lock; try restarting transaction")
DELETE_DENIED = (1142, "DELETE command denied to user 'pasarguard'@'localhost' for table 'node_user_usages'")
RETENTION_DAYS = 30
EXPIRED_AGES = (45, 40, 31)
RECENT_AGES = (29, 1)
EVERY_AGE = sorted((*EXPIRED_AGES, *RECENT_AGES))
WRITER_ROWS = 200
WRITER_MARK = 1_000
INNODB_TRX_POLL_SECONDS = 0.25


@dataclass
class CleanupDeletes:
    fault: tuple[int, str] | None = None
    failures: int | None = 0
    attempts: int = 0
    injected: int = 0
    errors: list[tuple[str, object]] = field(default_factory=list)


def _is_cleanup_delete(statement: str) -> bool:
    return statement.lstrip().upper().startswith("DELETE FROM NODE_USER_USAGES")


@contextmanager
def watched_deletes(fault: tuple[int, str] | None = None, failures: int | None = 0):
    deletes = CleanupDeletes(fault, failures)

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        if not _is_cleanup_delete(statement):
            return
        deletes.attempts += 1
        if deletes.fault is not None and (deletes.failures is None or deletes.injected < deletes.failures):
            deletes.injected += 1
            raise OperationalError(statement, parameters, DriverOperationalError(*deletes.fault))

    def handle_error(context):
        verb = (context.statement or "").split(None, 1)[:1]
        reason = getattr(context.original_exception, "args", ())[:1]
        deletes.errors.append((verb[0].upper() if verb else "", reason[0] if reason else None))

    sync_engine = test_engine.sync_engine
    event.listen(sync_engine, "before_cursor_execute", before_cursor_execute)
    event.listen(sync_engine, "handle_error", handle_error)
    try:
        yield deletes
    finally:
        event.remove(sync_engine, "handle_error", handle_error)
        event.remove(sync_engine, "before_cursor_execute", before_cursor_execute)


@pytest.fixture
def job_on_the_test_database(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(base, "SessionLocal", TestSession)
    monkeypatch.setattr(record_usages, "engine", test_engine)
    monkeypatch.setattr(record_usages, "_dialect_cache", [])
    monkeypatch.setattr(job.job_settings, "node_user_usages_retention_days", RETENTION_DAYS)


@pytest.fixture
async def history_owner():
    now = datetime.now(UTC)
    async with GetTestDB() as db:
        user = User(username=f"usage-cleanup-{uuid4().hex[:12]}")
        db.add(user)
        await db.flush()
        owner = user.id
        for age in (*EXPIRED_AGES, *RECENT_AGES):
            db.add(NodeUserUsage(created_at=now - timedelta(days=age), user_id=owner, node_id=None, used_traffic=age))
            await db.flush()
        await db.commit()
    yield owner
    async with GetTestDB() as db:
        await db.execute(delete(NodeUserUsage).where(NodeUserUsage.user_id == owner))
        await db.execute(delete(User).where(User.id == owner))
        await db.commit()


async def _marks_left(owner: int) -> list[int]:
    async with GetTestDB() as db:
        return sorted(
            (await db.scalars(select(NodeUserUsage.used_traffic).where(NodeUserUsage.user_id == owner))).all()
        )


async def _run_job() -> tuple | None:
    try:
        await job.cleanup_node_user_usages()
    except OperationalError as error:
        return getattr(error.orig, "args", (str(error),))
    return None


@pytest.mark.asyncio
async def test_a_deadlocked_delete_is_retried_and_the_run_still_removes_every_expired_row(
    monkeypatch: pytest.MonkeyPatch, job_on_the_test_database, history_owner
):
    monkeypatch.setattr(job, "DELETE_CHUNK", 2)

    with watched_deletes(DEADLOCK, failures=1) as deletes:
        failure = await _run_job()

    assert (failure, deletes.injected, await _marks_left(history_owner)) == (None, 1, sorted(RECENT_AGES))


@pytest.mark.asyncio
async def test_a_refused_delete_is_raised_at_once_and_removes_nothing(job_on_the_test_database, history_owner):
    with watched_deletes(DELETE_DENIED, failures=1) as deletes:
        failure = await _run_job()

    assert (failure, deletes.attempts, await _marks_left(history_owner)) == (DELETE_DENIED, 1, EVERY_AGE)


@pytest.mark.asyncio
async def test_a_deadlock_that_never_clears_is_raised_after_the_retry_budget(job_on_the_test_database, history_owner):
    with watched_deletes(DEADLOCK, failures=None) as deletes:
        failure = await _run_job()

    assert (failure, deletes.attempts, await _marks_left(history_owner)) == (
        DEADLOCK,
        record_usages.DEADLOCK_MAX_RETRIES,
        EVERY_AGE,
    )


async def _until_the_cleanup_delete_waits_for_a_row_lock(timeout: float = 20.0) -> None:
    waiting = text(
        "SELECT COUNT(*) FROM information_schema.INNODB_TRX WHERE trx_state = 'LOCK WAIT' AND trx_query LIKE :query"
    ).bindparams(bindparam("query", "DELETE FROM node_user_usages%"))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    async with test_engine.connect() as conn:
        while not (await conn.execute(waiting)).scalar_one():
            if loop.time() > deadline:
                raise AssertionError("the cleanup DELETE never waited for the row the writer holds")
            await conn.rollback()
            await asyncio.sleep(INNODB_TRX_POLL_SECONDS)


async def _writer_locking_in_the_opposite_order(
    owner: int, oldest: int, newest: int, holding: asyncio.Event
) -> tuple | None:
    now = datetime.now(UTC)
    written = [
        {"created_at": now - timedelta(minutes=minute), "user_id": owner, "node_id": None, "used_traffic": WRITER_MARK}
        for minute in range(1, WRITER_ROWS + 1)
    ]
    bump = NodeUserUsage.used_traffic + 1
    try:
        async with test_engine.connect() as conn, conn.begin():
            await conn.execute(NodeUserUsage.__table__.insert(), written)
            await conn.execute(update(NodeUserUsage).where(NodeUserUsage.id == newest).values(used_traffic=bump))
            holding.set()
            await _until_the_cleanup_delete_waits_for_a_row_lock()
            await conn.execute(update(NodeUserUsage).where(NodeUserUsage.id == oldest).values(used_traffic=bump))
    except OperationalError as error:
        return getattr(error.orig, "args", (str(error),))
    return None


@pytest.mark.skipif(
    sql_family(test_engine.dialect.name) != "mysql", reason="a real InnoDB deadlock needs MySQL or MariaDB"
)
@pytest.mark.asyncio
async def test_a_real_deadlock_with_a_writer_locking_in_the_opposite_order_is_retried(
    job_on_the_test_database, history_owner
):
    cutoff = datetime.now(UTC) - timedelta(days=RETENTION_DAYS)
    async with GetTestDB() as db:
        await db.execute(
            delete(NodeUserUsage).where(NodeUserUsage.created_at < cutoff, NodeUserUsage.user_id != history_owner)
        )
        await db.commit()
        expired = (
            await db.scalars(
                select(NodeUserUsage.id)
                .where(NodeUserUsage.user_id == history_owner, NodeUserUsage.created_at < cutoff)
                .order_by(NodeUserUsage.id)
            )
        ).all()

    holding = asyncio.Event()
    with watched_deletes() as deletes:
        writer = asyncio.create_task(
            _writer_locking_in_the_opposite_order(history_owner, expired[0], expired[-1], holding)
        )
        await asyncio.wait_for(holding.wait(), timeout=30)
        failure = await _run_job()
        writer_failure = await writer

    assert (failure, writer_failure, deletes.errors, deletes.attempts) == (None, None, [("DELETE", 1213)], 2)
    assert await _marks_left(history_owner) == sorted(RECENT_AGES) + [WRITER_MARK] * WRITER_ROWS
