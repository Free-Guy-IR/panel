import time

import sqlalchemy as sa
from alembic import op

from app.db.compiles_types import SqliteCompatibleBigInteger

revision = "491d5e850252"
down_revision = "1b21856ee0ec"
branch_labels = None
depends_on = None

GUARDED_MERGES = ("b708c8d4fc31", "fd33c6013baa")
ROLLBACK_FLAG = "fork_db_rollback"


def counter_row() -> dict:
    return {"id": 1, "value": time.time_ns() // 1_000}


def upgrade() -> None:
    op.create_table(
        "fork_speed_level",
        sa.Column("id", SqliteCompatibleBigInteger(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("down_mbps", sa.Integer(), nullable=False),
        sa.Column("up_mbps", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("name <> ''", name=op.f("ck_fork_speed_level_name_not_empty")),
        sa.CheckConstraint("down_mbps >= 1", name=op.f("ck_fork_speed_level_down_mbps_positive")),
        sa.CheckConstraint("up_mbps IS NULL OR up_mbps >= 1", name=op.f("ck_fork_speed_level_up_mbps_positive")),
        sa.PrimaryKeyConstraint("id", name="pk_fork_speed_level"),
        sa.UniqueConstraint("name", name="uq_fork_speed_level_name"),
    )
    op.create_table(
        "fork_user_speed_assignment",
        sa.Column("user_id", SqliteCompatibleBigInteger(), autoincrement=False, nullable=False),
        sa.Column("level_id", SqliteCompatibleBigInteger(), nullable=False),
        sa.Column("cap_revision", sa.BigInteger(), nullable=False),
        sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("nodes_limited", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("inbound_tags", sa.JSON(none_as_null=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_fork_user_speed_assignment_user_id_users", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["level_id"],
            ["fork_speed_level.id"],
            name="fk_fork_user_speed_assignment_level_id_fork_speed_level",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("user_id", name="pk_fork_user_speed_assignment"),
    )
    op.create_index("ix_fork_user_speed_assignment_level_id", "fork_user_speed_assignment", ["level_id"])
    op.create_table(
        "fork_user_speed_node",
        sa.Column("user_id", SqliteCompatibleBigInteger(), nullable=False),
        sa.Column("node_id", SqliteCompatibleBigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["fork_user_speed_assignment.user_id"],
            name="fk_fork_user_speed_node_user_id_fork_user_speed_assignment",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["node_id"], ["nodes.id"], name="fk_fork_user_speed_node_node_id_nodes", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("user_id", "node_id", name="pk_fork_user_speed_node"),
    )
    op.create_index("ix_fork_user_speed_node_node_id", "fork_user_speed_node", ["node_id"])
    op.create_table(
        "fork_node_cap_status",
        sa.Column("node_id", SqliteCompatibleBigInteger(), autoincrement=False, nullable=False),
        sa.Column("user_id", SqliteCompatibleBigInteger(), autoincrement=False, nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("confirmed_revision", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("reason", sa.String(length=512), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "state IN ('applied', 'not_applied', 'not_supported')", name=op.f("ck_fork_node_cap_status_state_known")
        ),
        sa.ForeignKeyConstraint(
            ["node_id"], ["nodes.id"], name="fk_fork_node_cap_status_node_id_nodes", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_fork_node_cap_status_user_id_users", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("node_id", "user_id", name="pk_fork_node_cap_status"),
    )
    op.create_index("ix_fork_node_cap_status_user_id", "fork_node_cap_status", ["user_id"])
    counter = op.create_table(
        "fork_speed_commit_counter",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("value", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_fork_speed_commit_counter"),
    )
    op.bulk_insert(counter, [counter_row()])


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


def _refuse_while_caps_are_held() -> None:
    connection = op.get_bind()
    capped = connection.execute(sa.text("SELECT COUNT(*) FROM fork_user_speed_assignment")).scalar()
    unconfirmed = connection.execute(
        sa.text("SELECT COUNT(*) FROM fork_node_cap_status WHERE state <> 'not_supported'")
    ).scalar()
    if capped or unconfirmed:
        raise RuntimeError(
            f"Refusing to drop the speed-cap tables: {capped} user(s) still hold a speed level and {unconfirmed} "
            "node cap state(s) are not cleared. Nodes keep enforcing their stored caps after these tables are gone, "
            "and the panel could no longer lift them. Remove every speed level assignment through the panel API "
            "first, wait until GET /api/fork/users/{username}/speed lists no node for any of those users, then "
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
        _refuse_while_caps_are_held()
    op.drop_table("fork_speed_commit_counter")
    op.drop_table("fork_node_cap_status")
    op.drop_table("fork_user_speed_node")
    op.drop_table("fork_user_speed_assignment")
    op.drop_table("fork_speed_level")
