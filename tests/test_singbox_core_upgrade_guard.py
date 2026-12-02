import pytest
from alembic.command import downgrade, upgrade
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

from app.fork.db_rollback import default_config
from tests.test_hosts_delete_permission_migration import _quiet, _scratch_database, _sync, _versions

BEFORE = "630e70c7172b"
GUARD = "1b21856ee0ec"
SPEED_CAPS = "491d5e850252"
GROUP_SPEED_RULES = "77aa5fcc3d67"
SPEED_TABLES = {
    "fork_speed_level",
    "fork_user_speed_assignment",
    "fork_user_speed_node",
    "fork_node_cap_status",
    "fork_speed_commit_counter",
}


def _schema(url: str) -> dict:
    engine = create_engine(_sync(url))
    try:
        inspector = inspect(engine)
        return {
            table: (
                sorted(
                    (column["name"], str(column["type"]), column["nullable"]) for column in inspector.get_columns(table)
                ),
                sorted((index["name"], tuple(index["column_names"])) for index in inspector.get_indexes(table)),
                sorted(
                    (tuple(fk["constrained_columns"]), fk["referred_table"], tuple(fk["referred_columns"]))
                    for fk in inspector.get_foreign_keys(table)
                ),
            )
            for table in inspector.get_table_names()
            if table != "alembic_version"
        }
    finally:
        engine.dispose()


def _add_singbox_core(url: str) -> int:
    engine = create_engine(_sync(url))
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO core_configs (name, type, config, exclude_inbound_tags, fallbacks_inbound_tags, "
                    "created_at, sort_order) VALUES ('old-hysteria', 'singbox', '{}', '', '', CURRENT_TIMESTAMP, 7)"
                )
            )
            return connection.execute(text("SELECT id FROM core_configs WHERE name = 'old-hysteria'")).scalar_one()
    finally:
        engine.dispose()


def _singbox_cores(url: str) -> list[tuple[int, str]]:
    engine = create_engine(_sync(url))
    try:
        with engine.connect() as connection:
            return [
                tuple(row)
                for row in connection.execute(text("SELECT id, name FROM core_configs WHERE type = 'singbox'"))
            ]
    finally:
        engine.dispose()


def test_the_guard_sits_on_the_node_retirements_and_is_the_parent_of_the_speed_caps_revision():
    script = ScriptDirectory.from_config(default_config())
    assert script.get_heads() == [GROUP_SPEED_RULES]
    assert script.get_revision(GROUP_SPEED_RULES).down_revision == SPEED_CAPS
    assert script.get_revision(SPEED_CAPS).down_revision == GUARD
    assert script.get_revision(GUARD).down_revision == BEFORE


def test_an_upgrade_with_a_singbox_core_is_refused_and_changes_nothing(tmp_path):
    with _scratch_database(tmp_path, "singbox_refused") as url:
        config = default_config(url)
        _quiet(upgrade, config, BEFORE)
        core_id = _add_singbox_core(url)
        schema_before = _schema(url)

        with pytest.raises(
            RuntimeError, match=rf'no longer runs sing-box cores, and core\(s\) {core_id} "old-hysteria"'
        ):
            _quiet(upgrade, config, "heads")

        assert _versions(url) == [BEFORE]
        assert _schema(url) == schema_before
        assert not SPEED_TABLES & set(_schema(url))
        assert _singbox_cores(url) == [(core_id, "old-hysteria")]


def test_without_singbox_cores_the_guard_upgrades_and_downgrades_without_touching_the_schema(tmp_path):
    with _scratch_database(tmp_path, "singbox_free") as url:
        config = default_config(url)
        _quiet(upgrade, config, BEFORE)
        schema_before = _schema(url)

        _quiet(upgrade, config, GUARD)
        assert _versions(url) == [GUARD]
        assert _schema(url) == schema_before

        _quiet(downgrade, config, BEFORE)
        assert _versions(url) == [BEFORE]
        assert _schema(url) == schema_before

        _quiet(upgrade, config, GUARD)
        assert _versions(url) == [GUARD]
        assert _schema(url) == schema_before
