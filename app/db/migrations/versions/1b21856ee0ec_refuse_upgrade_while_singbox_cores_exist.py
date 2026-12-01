import sqlalchemy as sa
from alembic import context, op

revision = "1b21856ee0ec"
down_revision = "630e70c7172b"
branch_labels = None
depends_on = None

GUARDED_MERGES = ("b708c8d4fc31", "fd33c6013baa")
ROLLBACK_FLAG = "fork_db_rollback"


def upgrade() -> None:
    cores = op.get_bind().execute(sa.text("SELECT id, name FROM core_configs WHERE type = 'singbox' ORDER BY id")).all()
    if cores:
        listed = ", ".join(f'{core_id} "{name}"' for core_id, name in cores)
        raise RuntimeError(
            f"Refusing to upgrade to {revision}: this panel no longer runs sing-box cores, and core(s) {listed} "
            "are sing-box cores. This step changed nothing. Run the previous panel version, move or delete the "
            "nodes that use these cores, delete the cores, then start this version again."
        )


def _plan_removes_a_guarded_merge() -> bool:
    migration_context = context.get_context()
    plan = migration_context.opts.get("fn")
    if plan is None:
        return True
    steps = plan(migration_context.get_current_heads(), migration_context)
    return any(
        not step.is_upgrade and set(GUARDED_MERGES) & set(step.from_revisions) for step in steps
    )


def downgrade() -> None:
    if not context.config.attributes.get(ROLLBACK_FLAG) and _plan_removes_a_guarded_merge():
        raise RuntimeError(
            f"Refusing a plain downgrade from {revision} past the guarded merges {', '.join(GUARDED_MERGES)}: "
            "nothing was changed. Run python -m app.fork.db_rollback --to <revision> instead."
        )
