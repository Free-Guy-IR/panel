import importlib.util
import os
import time
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.command import downgrade, upgrade
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.db.models import Base
from config import database_settings

ROOT = Path(__file__).resolve().parents[2]
VERSIONS = ROOT / "app" / "db" / "migrations" / "versions"
PREVIOUS_HEAD = "630e70c7172b"
SINGBOX_GUARD = "1b21856ee0ec"
SPEED_TABLES = (
    "fork_speed_level",
    "fork_user_speed_assignment",
    "fork_user_speed_node",
    "fork_node_cap_status",
    "fork_speed_commit_counter",
)
GITHUB_MODE = os.getenv("TEST_FROM", "local").lower() != "local"


def _migration():
    candidates = sorted(VERSIONS.glob("*_speed_caps.py"))
    assert len(candidates) == 1, [path.name for path in candidates]
    spec = importlib.util.spec_from_file_location("speed_caps_migration", candidates[0])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _config(url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "app" / "db" / "migrations"))
    config.set_main_option("sqlalchemy.url", url)
    return config


def _migrate(engine, config: Config, command, target: str) -> None:
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command(config, target)


def _sqlite_schema(engine) -> list[tuple]:
    with engine.connect() as connection:
        rows = connection.execute(
            text("SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name")
        )
        return [tuple(row) for row in rows]


def _schema(connection) -> dict:
    inspector = inspect(connection)
    described = {}
    for table in sorted(inspector.get_table_names()):
        described[table] = {
            "columns": [
                (column["name"], str(column["type"]), column["nullable"], str(column.get("default")))
                for column in inspector.get_columns(table)
            ],
            "primary_key": inspector.get_pk_constraint(table),
            "foreign_keys": sorted(
                (key["name"] or "", tuple(key["constrained_columns"]), key["referred_table"], str(key["options"]))
                for key in inspector.get_foreign_keys(table)
            ),
            "indexes": sorted(
                (index["name"], tuple(index["column_names"]), bool(index["unique"]))
                for index in inspector.get_indexes(table)
            ),
            "unique": sorted(
                (unique["name"] or "", tuple(unique["column_names"]))
                for unique in inspector.get_unique_constraints(table)
            ),
            "checks": sorted(
                (check["name"] or "", check["sqltext"]) for check in inspector.get_check_constraints(table)
            ),
        }
    return described


LATER_HOLDERS = ("DELETE FROM fork_speed_rule", "DELETE FROM fork_user_speed_group_cap")


def _revisions_above(revision: str) -> list:
    script = ScriptDirectory.from_config(_config("sqlite://"))
    above = []
    for later in script.iterate_revisions("heads", revision):
        if later.revision == revision:
            break
        above.append(later.module)
    return above


def _mentions(item, names: tuple[str, ...]) -> bool:
    if isinstance(item, (list, tuple)):
        return any(_mentions(part, names) for part in item)
    table = getattr(item, "table", None)
    return getattr(item, "name", None) in names or getattr(table, "name", None) in names or item in names


def test_the_migration_sits_right_after_the_singbox_guard_on_the_line_of_the_single_head():
    module = _migration()
    script = ScriptDirectory.from_config(_config("sqlite://"))

    assert module.down_revision == SINGBOX_GUARD
    assert script.get_revision(SINGBOX_GUARD).down_revision == PREVIOUS_HEAD
    assert len(script.get_heads()) == 1
    assert module.revision in {revision.revision for revision in script.iterate_revisions("heads", "base")}


def test_upgrade_then_downgrade_leaves_a_migrated_sqlite_schema_identical(tmp_path):
    url = f"sqlite:///{tmp_path / 'speed.db'}"
    config = _config(url)
    engine = create_engine(url)
    try:
        _migrate(engine, config, upgrade, PREVIOUS_HEAD)
        before = _sqlite_schema(engine)

        started = time.time_ns() // 1_000
        _migrate(engine, config, upgrade, "head")
        upgraded = _sqlite_schema(engine)
        with engine.connect() as connection:
            assert set(SPEED_TABLES) <= set(inspect(connection).get_table_names())
            (row,) = connection.execute(text("SELECT id, value FROM fork_speed_commit_counter")).all()
            assert row[0] == 1
            assert started <= row[1] <= time.time_ns() // 1_000
            keys = {
                (table, tuple(key["constrained_columns"])): (key["referred_table"], key["options"].get("ondelete"))
                for table in SPEED_TABLES
                for key in inspect(connection).get_foreign_keys(table)
            }
            assert keys == {
                ("fork_user_speed_assignment", ("user_id",)): ("users", "CASCADE"),
                ("fork_user_speed_assignment", ("level_id",)): ("fork_speed_level", "RESTRICT"),
                ("fork_user_speed_node", ("user_id",)): ("fork_user_speed_assignment", "CASCADE"),
                ("fork_user_speed_node", ("node_id",)): ("nodes", "CASCADE"),
                ("fork_node_cap_status", ("node_id",)): ("nodes", "CASCADE"),
                ("fork_node_cap_status", ("user_id",)): ("users", "CASCADE"),
            }
            drift = [diff for diff in compare_metadata(MigrationContext.configure(connection), Base.metadata)]
            assert [diff for diff in drift if _mentions(diff, SPEED_TABLES)] == []

        _migrate(engine, config, downgrade, PREVIOUS_HEAD)
        assert _sqlite_schema(engine) == before

        _migrate(engine, config, upgrade, "head")
        assert _sqlite_schema(engine) == upgraded
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "held",
    [
        [
            (
                "INSERT INTO fork_speed_level (id, name, down_mbps, up_mbps, created_at, updated_at) "
                "VALUES (1, 'ten', 10, NULL, '2026-12-01 00:00:00', '2026-12-01 00:00:00')"
            ),
            (
                "INSERT INTO fork_user_speed_assignment (user_id, level_id, cap_revision, assigned_at) "
                "VALUES (7, 1, 5, '2026-12-01 00:00:00')"
            ),
        ],
        [
            "INSERT INTO fork_node_cap_status (node_id, user_id, state, revision) VALUES (3, 7, 'not_applied', 6)",
        ],
    ],
    ids=["a user still holds a level", "a removal is not confirmed by a node"],
)
def test_the_downgrade_refuses_while_a_node_may_still_enforce_a_cap(tmp_path, held):
    url = f"sqlite:///{tmp_path / 'held.db'}"
    config = _config(url)
    engine = create_engine(url)
    try:
        _migrate(engine, config, upgrade, _migration().revision)
        with engine.begin() as connection:
            for statement in held:
                connection.execute(text(statement))

        with pytest.raises(RuntimeError, match="Remove every speed level assignment through the panel API"):
            _migrate(engine, config, downgrade, PREVIOUS_HEAD)

        with engine.connect() as connection:
            assert set(SPEED_TABLES) <= set(inspect(connection).get_table_names())
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all() == [
                _migration().revision
            ]
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM fork_node_cap_status"))
            connection.execute(text("DELETE FROM fork_user_speed_assignment"))
        _migrate(engine, config, downgrade, PREVIOUS_HEAD)
        with engine.connect() as connection:
            assert not set(SPEED_TABLES) & set(inspect(connection).get_table_names())
    finally:
        engine.dispose()


@pytest.mark.skipif(not GITHUB_MODE, reason="needs-a-server-database")
async def test_down_and_up_inside_one_postgresql_transaction_leave_the_schema_identical():
    if make_url(database_settings.url).get_backend_name() != "postgresql":
        pytest.skip("only PostgreSQL can roll back DDL, so only there can the shared database be rehearsed in place")
    module = _migration()
    above = _revisions_above(module.revision)
    engine = create_async_engine(database_settings.url, poolclass=NullPool)

    def rehearse(connection):
        before = _schema(connection)
        for statement in LATER_HOLDERS:
            connection.execute(text(statement))
        connection.execute(text("DELETE FROM fork_node_cap_status"))
        connection.execute(text("DELETE FROM fork_user_speed_assignment"))
        with Operations.context(MigrationContext.configure(connection, opts={"fn": lambda _heads, _context: []})):
            for later in above:
                later.downgrade()
            later_tables = set(_schema(connection))
            module.downgrade()
            without = _schema(connection)
            module.upgrade()
            for later in reversed(above):
                later.upgrade()
        return before, {table: shape for table, shape in without.items() if table in later_tables}, _schema(connection)

    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                before, without, after = await connection.run_sync(rehearse)
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()

    assert set(SPEED_TABLES) <= set(before)
    assert not set(SPEED_TABLES) & set(without)
    assert without == {table: shape for table, shape in before.items() if table in without}
    assert after == before
