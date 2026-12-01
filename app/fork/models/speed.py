from datetime import UTC, datetime as dt
from enum import StrEnum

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
    String,
    Table,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.compiles_types import SqliteCompatibleBigInteger

MAX_SPEED_LEVELS = 32
MAX_LEVEL_MBPS = 10_000
COUNTER_ROW_ID = 1
REASON_LENGTH = 512


class CapState(StrEnum):
    applied = "applied"
    not_applied = "not_applied"
    not_supported = "not_supported"


def _now() -> dt:
    return dt.now(UTC)


class SpeedLevel(Base):
    __tablename__ = "fork_speed_level"
    __table_args__ = (
        CheckConstraint("name <> ''", name="name_not_empty"),
        CheckConstraint("down_mbps >= 1", name="down_mbps_positive"),
        CheckConstraint("up_mbps IS NULL OR up_mbps >= 1", name="up_mbps_positive"),
    )

    id: Mapped[int] = mapped_column(SqliteCompatibleBigInteger, primary_key=True, init=False, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    down_mbps: Mapped[int] = mapped_column(Integer)
    up_mbps: Mapped[int | None] = mapped_column(Integer, default=None)
    created_at: Mapped[dt] = mapped_column(DateTime(timezone=True), default_factory=_now)
    updated_at: Mapped[dt] = mapped_column(DateTime(timezone=True), default_factory=_now)


class UserSpeedAssignment(Base):
    __tablename__ = "fork_user_speed_assignment"

    user_id: Mapped[int] = mapped_column(
        SqliteCompatibleBigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    level_id: Mapped[int] = mapped_column(
        SqliteCompatibleBigInteger, ForeignKey("fork_speed_level.id", ondelete="RESTRICT"), index=True
    )
    cap_revision: Mapped[int] = mapped_column(BigInteger)
    assigned_at: Mapped[dt] = mapped_column(DateTime(timezone=True), default_factory=_now)
    nodes_limited: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    inbound_tags: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True), default=None)


user_speed_nodes = Table(
    "fork_user_speed_node",
    Base.metadata,
    Column(
        "user_id",
        SqliteCompatibleBigInteger,
        ForeignKey("fork_user_speed_assignment.user_id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("node_id", SqliteCompatibleBigInteger, ForeignKey("nodes.id", ondelete="CASCADE"), primary_key=True),
    Index("ix_fork_user_speed_node_node_id", "node_id"),
)


class PerNodeCapStatus(Base):
    __tablename__ = "fork_node_cap_status"
    __table_args__ = (
        CheckConstraint("state IN ('applied', 'not_applied', 'not_supported')", name="state_known"),
        Index("ix_fork_node_cap_status_user_id", "user_id"),
    )

    node_id: Mapped[int] = mapped_column(
        SqliteCompatibleBigInteger,
        ForeignKey("nodes.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    user_id: Mapped[int] = mapped_column(
        SqliteCompatibleBigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    state: Mapped[str] = mapped_column(String(16))
    revision: Mapped[int] = mapped_column(BigInteger)
    confirmed_revision: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    reason: Mapped[str | None] = mapped_column(String(REASON_LENGTH), default=None)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    next_attempt_at: Mapped[dt | None] = mapped_column(DateTime(timezone=True), default=None)
    confirmed_at: Mapped[dt | None] = mapped_column(DateTime(timezone=True), default=None)


class SpeedCommitCounter(Base):
    __tablename__ = "fork_speed_commit_counter"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    value: Mapped[int] = mapped_column(BigInteger)
