from datetime import UTC, datetime as dt

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Table,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.compiles_types import SqliteCompatibleBigInteger

MAX_SPEED_RULES = 64
MAX_RULE_GROUPS = 100
FANOUT_ROW_ID = 1
DEFAULT_RULE_ZONE = "Asia/Tehran"
EVERY_DAY = 127
SCHEDULE_ALWAYS = "always"
SCHEDULE_WINDOW = "window"


def _now() -> dt:
    return dt.now(UTC)


class SpeedRule(Base):
    __tablename__ = "fork_speed_rule"
    __table_args__ = (
        CheckConstraint("name <> ''", name="name_not_empty"),
        CheckConstraint("days_mask BETWEEN 1 AND 127", name="days_mask_range"),
        CheckConstraint(
            "(schedule_mode = 'always' AND window_start_minute IS NULL AND window_end_minute IS NULL)"
            " OR (schedule_mode = 'window' AND window_start_minute BETWEEN 0 AND 1439"
            " AND window_end_minute BETWEEN 0 AND 1439 AND window_start_minute <> window_end_minute)",
            name="schedule_valid",
        ),
    )

    id: Mapped[int] = mapped_column(SqliteCompatibleBigInteger, primary_key=True, init=False, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    level_id: Mapped[int] = mapped_column(
        SqliteCompatibleBigInteger, ForeignKey("fork_speed_level.id", ondelete="RESTRICT"), index=True
    )
    active: Mapped[bool] = mapped_column(Boolean)
    state_revision: Mapped[int] = mapped_column(BigInteger)
    nodes_limited: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    inbound_tags: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True), default=None)
    schedule_mode: Mapped[str] = mapped_column(String(8), default=SCHEDULE_ALWAYS, server_default=SCHEDULE_ALWAYS)
    window_start_minute: Mapped[int | None] = mapped_column(SmallInteger, default=None)
    window_end_minute: Mapped[int | None] = mapped_column(SmallInteger, default=None)
    days_mask: Mapped[int] = mapped_column(SmallInteger, default=EVERY_DAY, server_default=str(EVERY_DAY))
    timezone: Mapped[str] = mapped_column(String(64), default=DEFAULT_RULE_ZONE, server_default=DEFAULT_RULE_ZONE)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    active_changed_at: Mapped[dt | None] = mapped_column(DateTime(timezone=True), default=None)
    created_at: Mapped[dt] = mapped_column(DateTime(timezone=True), default_factory=_now)
    updated_at: Mapped[dt] = mapped_column(DateTime(timezone=True), default_factory=_now)


speed_rule_groups = Table(
    "fork_speed_rule_group",
    Base.metadata,
    Column(
        "rule_id",
        SqliteCompatibleBigInteger,
        ForeignKey("fork_speed_rule.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("group_id", SqliteCompatibleBigInteger, ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True),
    Index("ix_fork_speed_rule_group_group_id", "group_id"),
)


speed_rule_nodes = Table(
    "fork_speed_rule_node",
    Base.metadata,
    Column(
        "rule_id",
        SqliteCompatibleBigInteger,
        ForeignKey("fork_speed_rule.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("node_id", SqliteCompatibleBigInteger, ForeignKey("nodes.id", ondelete="CASCADE"), primary_key=True),
    Index("ix_fork_speed_rule_node_node_id", "node_id"),
)


class SpeedRuleMember(Base):
    __tablename__ = "fork_speed_rule_member"
    __table_args__ = (Index("ix_fork_speed_rule_member_rule_id_user_id", "rule_id", "user_id"),)

    user_id: Mapped[int] = mapped_column(
        SqliteCompatibleBigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    rule_id: Mapped[int] = mapped_column(
        SqliteCompatibleBigInteger,
        ForeignKey("fork_speed_rule.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )


class UserSpeedGroupCap(Base):
    __tablename__ = "fork_user_speed_group_cap"

    user_id: Mapped[int] = mapped_column(
        SqliteCompatibleBigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    cap_revision: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[dt] = mapped_column(DateTime(timezone=True), default_factory=_now)


class SpeedFanout(Base):
    __tablename__ = "fork_speed_fanout"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    revision: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
