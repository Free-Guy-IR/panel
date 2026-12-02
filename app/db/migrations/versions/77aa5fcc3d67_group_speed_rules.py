import sqlalchemy as sa
from alembic import op

from app.db.compiles_types import SqliteCompatibleBigInteger

revision = "77aa5fcc3d67"
down_revision = "491d5e850252"
branch_labels = None
depends_on = None

GUARDED_MERGES = ("b708c8d4fc31", "fd33c6013baa")
ROLLBACK_FLAG = "fork_db_rollback"
SCHEDULE_VALID = (
    "(schedule_mode = 'always' AND window_start_minute IS NULL AND window_end_minute IS NULL)"
    " OR (schedule_mode = 'window' AND window_start_minute BETWEEN 0 AND 1439"
    " AND window_end_minute BETWEEN 0 AND 1439 AND window_start_minute <> window_end_minute)"
)


def fanout_row() -> dict:
    return {"id": 1, "revision": 0}


def upgrade() -> None:
    op.create_table(
        "fork_speed_rule",
        sa.Column("id", SqliteCompatibleBigInteger(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("level_id", SqliteCompatibleBigInteger(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("state_revision", sa.BigInteger(), nullable=False),
        sa.Column("nodes_limited", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("inbound_tags", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("schedule_mode", sa.String(length=8), server_default="always", nullable=False),
        sa.Column("window_start_minute", sa.SmallInteger(), nullable=True),
        sa.Column("window_end_minute", sa.SmallInteger(), nullable=True),
        sa.Column("days_mask", sa.SmallInteger(), server_default="127", nullable=False),
        sa.Column("timezone", sa.String(length=64), server_default="Asia/Tehran", nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default="1", nullable=False),
        sa.Column("active_changed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("name <> ''", name=op.f("ck_fork_speed_rule_name_not_empty")),
        sa.CheckConstraint("days_mask BETWEEN 1 AND 127", name=op.f("ck_fork_speed_rule_days_mask_range")),
        sa.CheckConstraint(SCHEDULE_VALID, name=op.f("ck_fork_speed_rule_schedule_valid")),
        sa.ForeignKeyConstraint(
            ["level_id"],
            ["fork_speed_level.id"],
            name="fk_fork_speed_rule_level_id_fork_speed_level",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_fork_speed_rule"),
        sa.UniqueConstraint("name", name="uq_fork_speed_rule_name"),
    )
    op.create_index("ix_fork_speed_rule_level_id", "fork_speed_rule", ["level_id"])
    op.create_table(
        "fork_speed_rule_group",
        sa.Column("rule_id", SqliteCompatibleBigInteger(), nullable=False),
        sa.Column("group_id", SqliteCompatibleBigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["rule_id"],
            ["fork_speed_rule.id"],
            name="fk_fork_speed_rule_group_rule_id_fork_speed_rule",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["group_id"], ["groups.id"], name="fk_fork_speed_rule_group_group_id_groups", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("rule_id", "group_id", name="pk_fork_speed_rule_group"),
    )
    op.create_index("ix_fork_speed_rule_group_group_id", "fork_speed_rule_group", ["group_id"])
    op.create_table(
        "fork_speed_rule_node",
        sa.Column("rule_id", SqliteCompatibleBigInteger(), nullable=False),
        sa.Column("node_id", SqliteCompatibleBigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["rule_id"],
            ["fork_speed_rule.id"],
            name="fk_fork_speed_rule_node_rule_id_fork_speed_rule",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["node_id"], ["nodes.id"], name="fk_fork_speed_rule_node_node_id_nodes", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("rule_id", "node_id", name="pk_fork_speed_rule_node"),
    )
    op.create_index("ix_fork_speed_rule_node_node_id", "fork_speed_rule_node", ["node_id"])
    op.create_table(
        "fork_speed_rule_member",
        sa.Column("user_id", SqliteCompatibleBigInteger(), autoincrement=False, nullable=False),
        sa.Column("rule_id", SqliteCompatibleBigInteger(), autoincrement=False, nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_fork_speed_rule_member_user_id_users", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["rule_id"],
            ["fork_speed_rule.id"],
            name="fk_fork_speed_rule_member_rule_id_fork_speed_rule",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", "rule_id", name="pk_fork_speed_rule_member"),
    )
    op.create_index("ix_fork_speed_rule_member_rule_id_user_id", "fork_speed_rule_member", ["rule_id", "user_id"])
    op.create_table(
        "fork_user_speed_group_cap",
        sa.Column("user_id", SqliteCompatibleBigInteger(), autoincrement=False, nullable=False),
        sa.Column("cap_revision", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_fork_user_speed_group_cap_user_id_users", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("user_id", name="pk_fork_user_speed_group_cap"),
    )
    fanout = op.create_table(
        "fork_speed_fanout",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("revision", sa.BigInteger(), server_default="0", nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_fork_speed_fanout"),
    )
    op.bulk_insert(fanout, [fanout_row()])


def _rollback_flagged(migration_context) -> bool:
    environment = getattr(migration_context, "environment_context", None)
    config = getattr(environment, "config", None)
    return bool(config is not None and config.attributes.get(ROLLBACK_FLAG))


def _plan_removes_a_guarded_merge(migration_context) -> bool:
    plan = migration_context.opts.get("fn")
    if plan is None:
        return True
    steps = plan(migration_context.get_current_heads(), migration_context)
    return any(not step.is_upgrade and set(GUARDED_MERGES) & set(step.from_revisions) for step in steps)


def _refuse_while_rules_govern_users() -> None:
    connection = op.get_bind()
    rules = connection.execute(sa.text("SELECT COUNT(*) FROM fork_speed_rule")).scalar()
    governed = connection.execute(sa.text("SELECT COUNT(*) FROM fork_user_speed_group_cap")).scalar()
    if rules or governed:
        raise RuntimeError(
            f"Refusing to drop the group speed rule tables: {rules} rule(s) still exist and {governed} user(s) are "
            "still governed by them. Nodes keep enforcing the caps those rules sent after these tables are gone. "
            "Delete every rule through the panel API (DELETE /api/fork/speed-rules/{rule_id}) first, wait until "
            "GET /api/fork/users/{username}/speed shows no node as not_applied for the users they governed, then "
            "retry the downgrade. Nothing was changed."
        )


def downgrade() -> None:
    migration_context = op.get_context()
    if not _rollback_flagged(migration_context) and _plan_removes_a_guarded_merge(migration_context):
        raise RuntimeError(
            f"Refusing a plain downgrade from {revision} past the guarded merges {', '.join(GUARDED_MERGES)}: "
            "nothing was changed. Run python -m app.fork.db_rollback --to <revision> instead."
        )
    if not migration_context.as_sql:
        _refuse_while_rules_govern_users()
    op.drop_table("fork_speed_fanout")
    op.drop_table("fork_user_speed_group_cap")
    op.drop_table("fork_speed_rule_member")
    op.drop_table("fork_speed_rule_node")
    op.drop_table("fork_speed_rule_group")
    op.drop_table("fork_speed_rule")
