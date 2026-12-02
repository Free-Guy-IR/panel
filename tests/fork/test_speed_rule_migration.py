import importlib.util
import os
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
from app.fork.migration_guards import REVISION_OBJECTS, SPEED_REVISION_SOURCES, TABLE_REFILLS
from config import database_settings

ROOT = Path(__file__).resolve().parents[2]
VERSIONS = ROOT / "app" / "db" / "migrations" / "versions"
SPEED_CAPS = "491d5e850252"
RULE_TABLES = (
    "fork_speed_rule",
    "fork_speed_rule_group",
    "fork_speed_rule_node",
    "fork_speed_rule_member",
    "fork_user_speed_group_cap",
    "fork_speed_fanout",
)
RULE_INDEXES = {
    ("fork_speed_rule", "ix_fork_speed_rule_level_id", ("level_id",)),
    ("fork_speed_rule_group", "ix_fork_speed_rule_group_group_id", ("group_id",)),
    ("fork_speed_rule_node", "ix_fork_speed_rule_node_node_id", ("node_id",)),
    ("fork_speed_rule_member", "ix_fork_speed_rule_member_rule_id_user_id", ("rule_id", "user_id")),
}
GITHUB_MODE = os.getenv("TEST_FROM", "local").lower() != "local"
HELD_RULE = (
    (
        "INSERT INTO fork_speed_level (id, name, down_mbps, up_mbps, created_at, updated_at) "
        "VALUES (1, 'ten', 10, NULL, '2026-12-01 00:00:00', '2026-12-01 00:00:00')"
    ),
    (
        "INSERT INTO fork_speed_rule (id, name, level_id, active, state_revision, nodes_limited, schedule_mode, "
        "days_mask, timezone, enabled, created_at, updated_at) VALUES (1, 'night', 1, 1, 5, 0, 'always', 127, "
        "'Asia/Tehran', 1, '2026-12-01 00:00:00', '2026-12-01 00:00:00')"
    ),
)


def _migration():
    candidates = sorted(VERSIONS.glob("*_group_speed_rules.py"))
    assert len(candidates) == 1, [path.name for path in candidates]
    spec = importlib.util.spec_from_file_location("group_speed_rules_migration", candidates[0])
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


def _mentions(item, names: tuple[str, ...]) -> bool:
    if isinstance(item, (list, tuple)):
        return any(_mentions(part, names) for part in item)
    table = getattr(item, "table", None)
    return getattr(item, "name", None) in names or getattr(table, "name", None) in names or item in names


def test_the_migration_is_the_single_head_right_after_the_speed_caps_revision():
    module = _migration()
    script = ScriptDirectory.from_config(_config("sqlite://"))

    assert module.down_revision == SPEED_CAPS
    assert script.get_heads() == [module.revision]


def test_the_migration_guards_own_every_new_table_index_and_revision_source():
    module = _migration()
    owned = {revision: (tables, indexes) for revision, tables, indexes in REVISION_OBJECTS}

    assert set(owned[module.revision][0]) == set(RULE_TABLES)
    assert set(owned[module.revision][1]) == RULE_INDEXES
    assert {
        ("fork_user_speed_group_cap", "cap_revision"),
        ("fork_speed_rule", "state_revision"),
        ("fork_speed_fanout", "revision"),
    } <= set(SPEED_REVISION_SOURCES)
    assert "fork_speed_fanout" in TABLE_REFILLS


def test_upgrade_then_downgrade_leaves_a_migrated_sqlite_schema_identical(tmp_path):
    url = f"sqlite:///{tmp_path / 'rules.db'}"
    config = _config(url)
    engine = create_engine(url)
    try:
        _migrate(engine, config, upgrade, SPEED_CAPS)
        before = _sqlite_schema(engine)

        _migrate(engine, config, upgrade, "head")
        upgraded = _sqlite_schema(engine)
        with engine.connect() as connection:
            assert set(RULE_TABLES) <= set(inspect(connection).get_table_names())
            assert connection.execute(text("SELECT id, revision FROM fork_speed_fanout")).all() == [(1, 0)]
            keys = {
                (table, tuple(key["constrained_columns"])): (key["referred_table"], key["options"].get("ondelete"))
                for table in RULE_TABLES
                for key in inspect(connection).get_foreign_keys(table)
            }
            assert keys == {
                ("fork_speed_rule", ("level_id",)): ("fork_speed_level", "RESTRICT"),
                ("fork_speed_rule_group", ("rule_id",)): ("fork_speed_rule", "CASCADE"),
                ("fork_speed_rule_group", ("group_id",)): ("groups", "CASCADE"),
                ("fork_speed_rule_node", ("rule_id",)): ("fork_speed_rule", "CASCADE"),
                ("fork_speed_rule_node", ("node_id",)): ("nodes", "CASCADE"),
                ("fork_speed_rule_member", ("user_id",)): ("users", "CASCADE"),
                ("fork_speed_rule_member", ("rule_id",)): ("fork_speed_rule", "CASCADE"),
                ("fork_user_speed_group_cap", ("user_id",)): ("users", "CASCADE"),
            }
            indexes = {
                (table, index["name"], tuple(index["column_names"]))
                for table in RULE_TABLES
                for index in inspect(connection).get_indexes(table)
            }
            assert RULE_INDEXES <= indexes
            drift = [diff for diff in compare_metadata(MigrationContext.configure(connection), Base.metadata)]
            assert [diff for diff in drift if _mentions(diff, RULE_TABLES)] == []

        _migrate(engine, config, downgrade, SPEED_CAPS)
        assert _sqlite_schema(engine) == before

        _migrate(engine, config, upgrade, "head")
        assert _sqlite_schema(engine) == upgraded
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "check",
    [
        (
            "INSERT INTO fork_speed_rule (name, level_id, active, state_revision, schedule_mode, window_start_minute, "
            "window_end_minute, created_at, updated_at) VALUES ('a', 1, 1, 1, 'window', 480, 480, '2026-12-01', "
            "'2026-12-01')"
        ),
        (
            "INSERT INTO fork_speed_rule (name, level_id, active, state_revision, schedule_mode, window_start_minute, "
            "created_at, updated_at) VALUES ('b', 1, 1, 1, 'always', 480, '2026-12-01', '2026-12-01')"
        ),
        (
            "INSERT INTO fork_speed_rule (name, level_id, active, state_revision, schedule_mode, window_start_minute, "
            "window_end_minute, created_at, updated_at) VALUES ('c', 1, 1, 1, 'window', 480, 1440, '2026-12-01', "
            "'2026-12-01')"
        ),
        (
            "INSERT INTO fork_speed_rule (name, level_id, active, state_revision, days_mask, created_at, updated_at) "
            "VALUES ('d', 1, 1, 1, 0, '2026-12-01', '2026-12-01')"
        ),
        (
            "INSERT INTO fork_speed_rule (name, level_id, active, state_revision, created_at, updated_at) "
            "VALUES ('', 1, 1, 1, '2026-12-01', '2026-12-01')"
        ),
    ],
    ids=["start equals end", "always with a time", "minute past the day", "no day", "empty name"],
)
def test_the_schema_refuses_a_rule_the_api_would_refuse(tmp_path, check):
    url = f"sqlite:///{tmp_path / 'checks.db'}"
    config = _config(url)
    engine = create_engine(url)
    try:
        _migrate(engine, config, upgrade, "head")
        with engine.begin() as connection:
            connection.execute(text(HELD_RULE[0]))
        with pytest.raises(Exception, match="CHECK constraint failed"), engine.begin() as connection:
            connection.execute(text(check))
    finally:
        engine.dispose()


def test_the_downgrade_refuses_while_a_rule_exists_and_changes_nothing(tmp_path):
    url = f"sqlite:///{tmp_path / 'held.db'}"
    config = _config(url)
    engine = create_engine(url)
    try:
        _migrate(engine, config, upgrade, "head")
        with engine.begin() as connection:
            for statement in HELD_RULE:
                connection.execute(text(statement))

        with pytest.raises(RuntimeError, match="Delete every rule through the panel API"):
            _migrate(engine, config, downgrade, SPEED_CAPS)

        with engine.connect() as connection:
            assert set(RULE_TABLES) <= set(inspect(connection).get_table_names())
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all() == [
                _migration().revision
            ]
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM fork_speed_rule"))
        _migrate(engine, config, downgrade, SPEED_CAPS)
        with engine.connect() as connection:
            assert not set(RULE_TABLES) & set(inspect(connection).get_table_names())
    finally:
        engine.dispose()


def test_the_downgrade_refuses_while_a_user_is_still_governed(tmp_path):
    url = f"sqlite:///{tmp_path / 'governed.db'}"
    config = _config(url)
    engine = create_engine(url)
    try:
        _migrate(engine, config, upgrade, "head")
        with engine.begin() as connection:
            connection.execute(
                text("INSERT INTO fork_user_speed_group_cap (user_id, cap_revision, updated_at) VALUES (7, 9, '2026')")
            )

        with pytest.raises(RuntimeError, match="1 user\\(s\\) are still governed"):
            _migrate(engine, config, downgrade, SPEED_CAPS)
    finally:
        engine.dispose()


@pytest.mark.skipif(not GITHUB_MODE, reason="needs-a-server-database")
async def test_down_and_up_inside_one_postgresql_transaction_leave_the_schema_identical():
    if make_url(database_settings.url).get_backend_name() != "postgresql":
        pytest.skip("only PostgreSQL can roll back DDL, so only there can the shared database be rehearsed in place")
    module = _migration()
    engine = create_async_engine(database_settings.url, poolclass=NullPool)

    def rehearse(connection):
        before = _schema(connection)
        connection.execute(text("DELETE FROM fork_speed_rule"))
        connection.execute(text("DELETE FROM fork_user_speed_group_cap"))
        with Operations.context(MigrationContext.configure(connection, opts={"fn": lambda _heads, _context: []})):
            module.downgrade()
            without = _schema(connection)
            module.upgrade()
        return before, without, _schema(connection)

    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                before, without, after = await connection.run_sync(rehearse)
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()

    assert set(RULE_TABLES) <= set(before)
    assert not set(RULE_TABLES) & set(without)
    assert without == {table: shape for table, shape in before.items() if table not in RULE_TABLES}
    assert after == before
