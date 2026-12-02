import hashlib
import importlib.util
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from alembic.command import downgrade, upgrade
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import create_engine, inspect, text

from app.fork import db_rollback
from app.fork.db_rollback import ROLLBACK_FLAG, RollbackError, current_heads, default_config, main, rollback
from app.fork.migration_guards import MIGRATION_OWNED_TABLES, StrayMigrationObjectError

ROOT = Path(__file__).resolve().parents[1]
PROD_REVISION = "e5a9c3f1b7d2"
PROD_COMMIT = "d46a03b65e2afc126aa18ed11638ec143585f725"
PROD_GRAPH_SIZE = 181
PROD_GRAPH_FINGERPRINT = "d79312d7f29e86ea99c3c6f540ad366673bbe6c109d4c576c2e3e7551b63e040"
OFFICIAL_REVISION = "d8b2c4f60a17"
OFFICIAL_COMMIT = "72ad0e4a53dd5ce56d651a98ca005c3014cae0c3"
OFFICIAL_GRAPH_SIZE = 180
OFFICIAL_GRAPH_FINGERPRINT = "9f251514d0c297e705615cce4fa14bb5ccb8466e889d6b9eac07062b27b44023"
PASSKEY_TABLES = {"admin_passkeys", "passkey_challenges"}
RELEASE_ONLY_TABLES = {
    "pending_user_resyncs",
    "node_stat_acks",
    "proxy_secret_claims",
    "pending_node_removals",
    "node_retirements",
    "fork_speed_level",
    "fork_user_speed_assignment",
    "fork_user_speed_node",
    "fork_node_cap_status",
    "fork_speed_commit_counter",
    "fork_speed_rule",
    "fork_speed_rule_group",
    "fork_speed_rule_node",
    "fork_speed_rule_member",
    "fork_user_speed_group_cap",
    "fork_speed_fanout",
}
RELEASE_HEAD = "77aa5fcc3d67"
SPEED_CAPS = "491d5e850252"
SINGBOX_GUARD = "1b21856ee0ec"
NODE_RETIREMENTS = "630e70c7172b"
HOSTS_DELETE = "2d198a5a8068"
FORK_RELEASE_HEAD = "e79833e2a0b2"
GUARDED_MERGE = "fd33c6013baa"
UPSTREAM_MERGE = "b708c8d4fc31"
UPSTREAM_TIP = "1a2b3c4d5e6f"
UPSTREAM_STEPS = [
    "alembic downgrade 1a2b3c4d5e6f@-1",
    "alembic downgrade f0420da90ff1@-1",
    "alembic downgrade e5a7c3f9b214@-1",
    "alembic downgrade b849540d85bb@-1",
    "alembic downgrade c8d2e4f6a1b3@-1",
    "alembic downgrade a8c2d491e705@-1",
    "alembic downgrade a4d8c7e91b32@-1",
    "alembic downgrade d73f8a2c4e91@-1",
    "alembic downgrade 86f7c2a14d3e@-1",
    "alembic downgrade b7e2c4d91f60@-1",
]
LOOPBACK_REWRITE = "bfd88026565b"


def _database(tmp_path, name="rollback.sqlite3"):
    path = tmp_path / name
    return default_config(f"sqlite+aiosqlite:///{path}"), f"sqlite:///{path}"


def _versions(sync_url):
    with create_engine(sync_url).connect() as connection:
        return sorted(row[0] for row in connection.execute(text("SELECT version_num FROM alembic_version")))


def _schema(sync_url):
    inspector = inspect(create_engine(sync_url))
    shape = {}
    for table in inspector.get_table_names():
        if table == "alembic_version":
            continue
        shape[table] = (
            sorted(
                (column["name"], str(column["type"]), column["nullable"]) for column in inspector.get_columns(table)
            ),
            sorted(
                (index["name"], tuple(index["column_names"]), bool(index["unique"]))
                for index in inspector.get_indexes(table)
            ),
            sorted(
                (tuple(fk["constrained_columns"]), fk["referred_table"], tuple(fk["referred_columns"]))
                for fk in inspector.get_foreign_keys(table)
            ),
        )
    return shape


def _rows(sync_url):
    engine = create_engine(sync_url)
    tables = [table for table in inspect(engine).get_table_names() if table != "alembic_version"]
    with engine.connect() as connection:
        return {
            table: sorted(map(repr, connection.execute(text(f'SELECT * FROM "{table}"')).all())) for table in tables
        }


def _seed(sync_url):
    with create_engine(sync_url).begin() as connection:
        connection.execute(
            text(
                "INSERT INTO users (id, username, status, used_traffic, data_limit_reset_strategy, proxy_settings, "
                "created_at, hwid_limit) VALUES (1, 'u1', 'active', 0, 'no_reset', '{}', '2026-08-08 00:00:00', 3)"
            )
        )


def _loopback_rewrite():
    path = next((ROOT / "app" / "db" / "migrations" / "versions").glob(f"{LOOPBACK_REWRITE}_*.py"))
    spec = importlib.util.spec_from_file_location(f"migration_{LOOPBACK_REWRITE}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.bind_client_listeners_to_loopback


def _rows_a_rollback_leaves(sync_url, tmp_path, name):
    copy = tmp_path / f"expected-{name}"
    shutil.copyfile(sync_url.removeprefix("sqlite:///"), copy)
    rewrite = _loopback_rewrite()
    with create_engine(f"sqlite:///{copy}").begin() as connection:
        templates = connection.execute(
            text("SELECT id, content FROM client_templates WHERE template_type = 'xray_subscription' AND is_system = 1")
        ).all()
        for template_id, content in templates:
            connection.execute(
                text("UPDATE client_templates SET content = :content WHERE id = :id"),
                {"content": rewrite(content), "id": template_id},
            )
        connection.execute(text("UPDATE users SET proxy_settings = json_set(proxy_settings, '$.masque', json('{}'))"))
    return _rows(f"sqlite:///{copy}")


def _at_release_head(tmp_path, name="rollback.sqlite3", revision=PROD_REVISION):
    config, sync_url = _database(tmp_path, name)
    upgrade(config, revision)
    _seed(sync_url)
    before = (_schema(sync_url), _rows_a_rollback_leaves(sync_url, tmp_path, name))
    upgrade(config, "heads")
    tables = set(inspect(create_engine(sync_url)).get_table_names())
    assert PASSKEY_TABLES | RELEASE_ONLY_TABLES <= tables
    assert current_heads(config) != (revision,)
    return config, sync_url, before


def _prod_graph_fingerprint(script, head):
    lines = []
    for revision in script.iterate_revisions(head, "base"):
        down = revision.down_revision
        down = ",".join(sorted(down)) if isinstance(down, tuple) else (down or "")
        lines.append(f"{revision.revision}<{down}")
    lines.sort()
    return len(lines), hashlib.sha256("\n".join(lines).encode()).hexdigest()


def test_the_prod_graph_is_exactly_the_lineage_of_the_prod_revision_here():
    script = ScriptDirectory.from_config(default_config())
    assert _prod_graph_fingerprint(script, PROD_REVISION) == (PROD_GRAPH_SIZE, PROD_GRAPH_FINGERPRINT)


def test_rollback_leaves_exactly_the_prod_revision_with_the_prod_schema_and_data(tmp_path):
    config, sync_url, (schema_before, rows_before) = _at_release_head(tmp_path)
    steps = []

    assert rollback(config, PROD_REVISION, echo=steps.append) == (PROD_REVISION,)

    assert _versions(sync_url) == [PROD_REVISION]
    assert _schema(sync_url) == schema_before
    assert _rows(sync_url) == rows_before
    assert set(MIGRATION_OWNED_TABLES) & set(schema_before) == set()
    assert not (PASSKEY_TABLES | RELEASE_ONLY_TABLES) & set(_schema(sync_url))
    assert [line for line in steps if line.startswith("alembic downgrade")] == [
        f"alembic downgrade {PROD_REVISION}",
        *UPSTREAM_STEPS,
        "alembic downgrade b4c7e8f1a2d3@-1",
        "alembic downgrade 9a5c2e7f1b4d@-1",
    ]


def _unguarded_plain_downgrade(config, target):
    config.attributes[ROLLBACK_FLAG] = True
    try:
        downgrade(config, target)
    finally:
        config.attributes.pop(ROLLBACK_FLAG, None)


def test_a_plain_downgrade_past_the_passkey_merge_is_refused_before_it_can_leave_two_heads(tmp_path):
    config, sync_url, (schema_before, rows_before) = _at_release_head(tmp_path)

    with pytest.raises(RuntimeError, match="python -m app.fork.db_rollback"):
        downgrade(config, PROD_REVISION)
    assert _versions(sync_url) == [RELEASE_HEAD]
    assert ROLLBACK_FLAG not in config.attributes

    rollback(config, FORK_RELEASE_HEAD, echo=lambda _line: None)
    with pytest.raises(RuntimeError, match="python -m app.fork.db_rollback"):
        downgrade(config, PROD_REVISION)

    assert _versions(sync_url) == [GUARDED_MERGE]
    assert ROLLBACK_FLAG not in config.attributes
    rollback(config, PROD_REVISION, echo=lambda _line: None)
    assert _versions(sync_url) == [PROD_REVISION]
    assert _schema(sync_url) == schema_before
    assert _rows(sync_url) == rows_before


def test_a_plain_downgrade_in_one_transaction_is_refused_and_changes_nothing(tmp_path):
    _config, sync_url, _before = _at_release_head(tmp_path)
    schema_at_head = _schema(sync_url)
    single = Config("alembic.ini")
    single.set_main_option("sqlalchemy.url", sync_url)

    with (
        pytest.raises(RuntimeError, match="python -m app.fork.db_rollback"),
        create_engine(sync_url).begin() as connection,
    ):
        single.attributes["connection"] = connection
        downgrade(single, PROD_REVISION)

    assert _versions(sync_url) == [RELEASE_HEAD]
    assert _schema(sync_url) == schema_at_head


def test_every_path_that_removes_the_passkey_merge_is_guarded(tmp_path):
    config, sync_url, _before = _at_release_head(tmp_path)
    for target in (FORK_RELEASE_HEAD, UPSTREAM_TIP, "b4c7e8f1a2d3", "base"):
        with pytest.raises(RuntimeError, match="python -m app.fork.db_rollback"):
            downgrade(config, target)
        assert _versions(sync_url) == [RELEASE_HEAD]
    downgrade(config, "-1")
    assert _versions(sync_url) == [SPEED_CAPS]
    downgrade(config, "-1")
    assert _versions(sync_url) == [SINGBOX_GUARD]
    downgrade(config, "-1")
    assert _versions(sync_url) == [NODE_RETIREMENTS]
    downgrade(config, "-1")
    assert _versions(sync_url) == [HOSTS_DELETE]
    downgrade(config, UPSTREAM_MERGE)
    assert _versions(sync_url) == [UPSTREAM_MERGE]
    for target in (FORK_RELEASE_HEAD, UPSTREAM_TIP, "b4c7e8f1a2d3", "base"):
        with pytest.raises(RuntimeError, match="python -m app.fork.db_rollback"):
            downgrade(config, target)
        assert _versions(sync_url) == [UPSTREAM_MERGE]
    with pytest.raises(CommandError, match="Ambiguous walk"):
        downgrade(config, "-1")
    assert _versions(sync_url) == [UPSTREAM_MERGE]

    rollback(config, FORK_RELEASE_HEAD, echo=lambda _line: None)
    downgrade(config, "0374ac83604b")
    assert _versions(sync_url) == ["0374ac83604b", LOOPBACK_REWRITE]

    for target in ("9a5c2e7f1b4d", "48a6bcb8bba1", "base"):
        with pytest.raises(RuntimeError, match="python -m app.fork.db_rollback"):
            downgrade(config, target)
        assert GUARDED_MERGE in _versions(sync_url)
    with pytest.raises(CommandError, match="Ambiguous walk"):
        downgrade(config, "b4c7e8f1a2d3@-1")
    assert GUARDED_MERGE in _versions(sync_url)


def _owe_a_node_stop(sync_url):
    with create_engine(sync_url).begin() as connection:
        connection.execute(
            text(
                "INSERT INTO node_retirements (node_id, name, connection_type, address, port, api_port, server_ca, "
                "api_key, proxy_url, default_timeout, internal_timeout, reason, created_at, next_attempt_at, attempts, "
                "last_error) VALUES (9, 'gone', 'grpc', 'gone.example', 62050, 62051, 'ca', NULL, NULL, 10, 15, "
                "'unreachable', '2026-11-11 00:00:00', '2026-11-11 00:01:00', 0, NULL)"
            )
        )


def _owed_node_stops(sync_url):
    with create_engine(sync_url).connect() as connection:
        return connection.execute(text("SELECT node_id, address FROM node_retirements")).all()


@pytest.mark.parametrize("target", [PROD_REVISION, FORK_RELEASE_HEAD, UPSTREAM_TIP, "base"])
def test_a_refused_plain_downgrade_keeps_the_owed_node_stops_and_changes_nothing(tmp_path, target):
    config, sync_url, _before = _at_release_head(tmp_path)
    _owe_a_node_stop(sync_url)
    schema_at_head = _schema(sync_url)

    with pytest.raises(RuntimeError, match="python -m app.fork.db_rollback"):
        downgrade(config, target)

    assert _versions(sync_url) == [RELEASE_HEAD]
    assert _schema(sync_url) == schema_at_head
    assert _owed_node_stops(sync_url) == [(9, "gone.example")]


@pytest.mark.parametrize(("target", "lands_on"), [(HOSTS_DELETE, HOSTS_DELETE), (UPSTREAM_MERGE, UPSTREAM_MERGE)])
def test_a_downgrade_that_keeps_the_guarded_merges_still_removes_the_node_retirements(tmp_path, target, lands_on):
    config, sync_url, _before = _at_release_head(tmp_path)
    _owe_a_node_stop(sync_url)

    downgrade(config, target)

    assert _versions(sync_url) == [lands_on]
    assert "node_retirements" not in _schema(sync_url)


def test_rollback_repairs_a_database_an_older_release_left_with_two_heads(tmp_path):
    config, sync_url, (schema_before, rows_before) = _at_release_head(tmp_path)
    _unguarded_plain_downgrade(config, PROD_REVISION)
    assert _versions(sync_url) == [UPSTREAM_TIP, PROD_REVISION]

    rollback(config, PROD_REVISION, echo=lambda _line: None)

    assert _versions(sync_url) == [PROD_REVISION]
    assert _schema(sync_url) == schema_before
    assert _rows(sync_url) == rows_before


def test_rollback_is_a_no_op_at_the_prod_revision_and_refuses_below_it(tmp_path):
    config, sync_url = _database(tmp_path)
    upgrade(config, PROD_REVISION)
    rows_before = _rows(sync_url)

    assert rollback(config, PROD_REVISION, echo=lambda _line: None) == (PROD_REVISION,)
    assert _rows(sync_url) == rows_before

    downgrade(config, "d8b2c4f60a17")
    with pytest.raises(RollbackError, match="not at or above"):
        rollback(config, PROD_REVISION, echo=lambda _line: None)
    assert _versions(sync_url) == ["d8b2c4f60a17"]


def test_rollback_refuses_an_unknown_target_or_database_revision(tmp_path):
    config, sync_url = _database(tmp_path)
    upgrade(config, PROD_REVISION)
    with pytest.raises(RollbackError, match="unknown target"):
        rollback(config, "ffffffffffff", echo=lambda _line: None)
    with create_engine(sync_url).begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num = 'ffffffffffff'"))
    with pytest.raises(RollbackError, match="does not know"):
        rollback(config, PROD_REVISION, echo=lambda _line: None)


def test_the_dry_run_changes_nothing(tmp_path, capsys):
    config, sync_url, _before = _at_release_head(tmp_path)
    heads_before = _versions(sync_url)

    assert main(["--to", PROD_REVISION, "--url", config.get_main_option("sqlalchemy.url"), "--dry-run"]) == 0

    assert _versions(sync_url) == heads_before
    printed = capsys.readouterr().out
    assert (
        "revisions to remove: 009f2a24cc7b, 0374ac83604b, 1a2b3c4d5e6f, 1b21856ee0ec, 2d198a5a8068, 2e045b99a67e, 491d5e850252, "
        "630e70c7172b, 6698b9a695e3, 6d8eb8fba21b, 77aa5fcc3d67, 8158387867c9, 86f7c2a14d3e, 9a5c2e7f1b4d, a4d8c7e91b32, a8c2d491e705, "
        "b176d23e434c, b4c7e8f1a2d3, b708c8d4fc31, b7e2c4d91f60, b849540d85bb, bfd88026565b, c8d2e4f6a1b3, d73f8a2c4e91, e5a7c3f9b214, "
        "e79833e2a0b2, e9a7edd9de06, f0420da90ff1, f7c63e209a37, fd192e9628a5, fd33c6013baa\n"
    ) in printed


def _prod_tree(tmp_path, commit=PROD_COMMIT, name="prod"):
    assert not subprocess.run(
        ["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=ROOT, capture_output=True, check=False
    ).returncode, f"the prod commit {commit} is not in this checkout; fetch the full history"
    tree = tmp_path / name
    tree.mkdir()
    archive = subprocess.run(
        [
            "git",
            "archive",
            commit,
            "app",
            "config.py",
            "role.py",
            "alembic.ini",
            "start.sh",
            "pyproject.toml",
            "uv.lock",
        ],
        cwd=ROOT,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["tar", "-x", "-C", str(tree)], input=archive.stdout, check=True, env={**os.environ, "COPYFILE_DISABLE": "1"}
    )
    return tree


def _prod_alembic(tree, url, *arguments):
    uv = shutil.which("uv")
    assert uv, "uv is required to run the production image's locked dependencies"
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "UV_NO_SYNC", "PYTHONPATH", "PYTHONHOME"}
    }
    env["SQLALCHEMY_DATABASE_URL"] = url
    env["PYTHONPATH"] = str(tree)
    return subprocess.run(
        [uv, "run", "--project", str(tree), "--frozen", "python", "-m", "alembic", *arguments],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )


def test_the_prod_image_starts_on_the_rolled_back_database_and_not_after_a_plain_downgrade(tmp_path):
    tree = _prod_tree(tmp_path)
    assert "python -m alembic upgrade head" in (tree / "start.sh").read_text()
    prod_script = ScriptDirectory(str(tree / "app" / "db" / "migrations"))
    assert prod_script.get_heads() == [PROD_REVISION]
    assert _prod_graph_fingerprint(prod_script, PROD_REVISION) == (PROD_GRAPH_SIZE, PROD_GRAPH_FINGERPRINT)

    config, sync_url, _before = _at_release_head(tmp_path)
    url = config.get_main_option("sqlalchemy.url")
    _unguarded_plain_downgrade(config, PROD_REVISION)
    assert _versions(sync_url) == [UPSTREAM_TIP, PROD_REVISION]
    refused = _prod_alembic(tree, url, "upgrade", "head")
    assert refused.returncode != 0
    assert f"Can't locate revision identified by '{UPSTREAM_TIP}'" in refused.stdout + refused.stderr

    rollback(config, PROD_REVISION, echo=lambda _line: None)
    upgrade(config, "heads")
    with pytest.raises(RuntimeError, match="python -m app.fork.db_rollback"):
        downgrade(config, PROD_REVISION)
    refused = _prod_alembic(tree, url, "upgrade", "head")
    assert refused.returncode != 0
    assert f"Can't locate revision identified by '{RELEASE_HEAD}'" in refused.stdout + refused.stderr

    rollback(config, PROD_REVISION, echo=lambda _line: None)
    started = _prod_alembic(tree, config.get_main_option("sqlalchemy.url"), "upgrade", "head")
    assert started.returncode == 0, started.stdout + started.stderr
    assert _versions(sync_url) == [PROD_REVISION]


def test_the_only_data_a_rollback_keeps_from_the_release_is_the_loopback_rewrite_and_an_empty_masque_object(
    tmp_path,
):
    config, sync_url = _database(tmp_path)
    upgrade(config, PROD_REVISION)
    _seed(sync_url)
    exact_prod_rows = _rows(sync_url)
    expected = _rows_a_rollback_leaves(sync_url, tmp_path, "rollback.sqlite3")
    upgrade(config, "heads")

    rollback(config, PROD_REVISION, echo=lambda _line: None)

    after = _rows(sync_url)
    assert after == expected
    changed = {table for table in after if after[table] != exact_prod_rows[table]}
    assert changed == {"client_templates", "users"}
    with create_engine(sync_url).connect() as connection:
        settings = connection.execute(text("SELECT proxy_settings FROM users")).scalars().all()
    assert settings == ['{"masque":{}}']
    with create_engine(sync_url).connect() as connection:
        listeners = connection.execute(
            text("SELECT content FROM client_templates WHERE template_type = 'xray_subscription' AND is_system = 1")
        ).scalar_one()
    assert '"0.0.0.0"' not in listeners.split('"inbounds"', 1)[1].split("]", 1)[0]


def test_the_official_rollback_revision_is_exactly_the_lineage_the_production_image_knows():
    script = ScriptDirectory.from_config(default_config())
    assert _prod_graph_fingerprint(script, OFFICIAL_REVISION) == (OFFICIAL_GRAPH_SIZE, OFFICIAL_GRAPH_FINGERPRINT)


def test_the_official_rollback_leaves_exactly_the_production_revision_with_its_schema_and_data(tmp_path):
    config, sync_url, (schema_before, rows_before) = _at_release_head(tmp_path, revision=OFFICIAL_REVISION)
    steps = []

    assert rollback(config, OFFICIAL_REVISION, echo=steps.append) == (OFFICIAL_REVISION,)

    assert _versions(sync_url) == [OFFICIAL_REVISION]
    assert _schema(sync_url) == schema_before
    assert _rows(sync_url) == rows_before
    assert "named_locks" not in _schema(sync_url)
    assert not (PASSKEY_TABLES | RELEASE_ONLY_TABLES) & set(_schema(sync_url))
    assert [line for line in steps if line.startswith("alembic downgrade")] == [
        f"alembic downgrade {OFFICIAL_REVISION}",
        *UPSTREAM_STEPS,
        "alembic downgrade b4c7e8f1a2d3@-1",
        "alembic downgrade 9a5c2e7f1b4d@-1",
    ]


def test_the_official_dry_run_lists_every_revision_the_rollback_removes(tmp_path, capsys):
    config, sync_url, _before = _at_release_head(tmp_path, revision=OFFICIAL_REVISION)
    heads_before = _versions(sync_url)

    assert main(["--to", OFFICIAL_REVISION, "--url", config.get_main_option("sqlalchemy.url"), "--dry-run"]) == 0

    assert _versions(sync_url) == heads_before
    assert (
        "revisions to remove: 009f2a24cc7b, 0374ac83604b, 1a2b3c4d5e6f, 1b21856ee0ec, 2d198a5a8068, 2e045b99a67e, 491d5e850252, "
        "630e70c7172b, 6698b9a695e3, 6d8eb8fba21b, 77aa5fcc3d67, 8158387867c9, 86f7c2a14d3e, 9a5c2e7f1b4d, a4d8c7e91b32, a8c2d491e705, "
        "b176d23e434c, b4c7e8f1a2d3, b708c8d4fc31, b7e2c4d91f60, b849540d85bb, bfd88026565b, c8d2e4f6a1b3, d73f8a2c4e91, e5a7c3f9b214, "
        "e5a9c3f1b7d2, e79833e2a0b2, e9a7edd9de06, f0420da90ff1, f7c63e209a37, fd192e9628a5, fd33c6013baa\n"
    ) in capsys.readouterr().out


def test_the_production_image_starts_only_on_a_database_rolled_back_to_the_official_revision(tmp_path):
    tree = _prod_tree(tmp_path, OFFICIAL_COMMIT, "production")
    assert "python -m alembic upgrade head" in (tree / "start.sh").read_text()
    prod_script = ScriptDirectory(str(tree / "app" / "db" / "migrations"))
    assert prod_script.get_heads() == [OFFICIAL_REVISION]
    assert _prod_graph_fingerprint(prod_script, OFFICIAL_REVISION) == (OFFICIAL_GRAPH_SIZE, OFFICIAL_GRAPH_FINGERPRINT)

    config, sync_url, _before = _at_release_head(tmp_path, revision=OFFICIAL_REVISION)
    url = config.get_main_option("sqlalchemy.url")
    refused = _prod_alembic(tree, url, "upgrade", "head")
    assert refused.returncode != 0
    assert "Can't locate revision identified by" in refused.stdout + refused.stderr

    rollback(config, OFFICIAL_REVISION, echo=lambda _line: None)
    started = _prod_alembic(tree, url, "upgrade", "head")
    assert started.returncode == 0, started.stdout + started.stderr
    assert _versions(sync_url) == [OFFICIAL_REVISION]


def test_a_rollback_refused_by_a_filled_stray_table_exits_2_with_the_refusal(monkeypatch, capsys):
    refusal = "table named_locks holds 1 rows although revision e5a9c3f1b7d2 is not applied; nothing was changed"

    def refuse(*_args, **_kwargs):
        raise StrayMigrationObjectError(refusal)

    monkeypatch.setattr(db_rollback, "rollback", refuse)

    assert main(["--to", PROD_REVISION, "--url", "sqlite:///unused.db"]) == 2

    assert capsys.readouterr().err == f"rollback refused: {refusal}\n"
