from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.fork.models.speed import MAX_LEVEL_MBPS, CapState

LevelName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Mbps = Annotated[int, Field(strict=True, ge=1, le=MAX_LEVEL_MBPS)]
NodeId = Annotated[int, Field(strict=True, ge=1)]
InboundTag = Annotated[str, StringConstraints(min_length=1, max_length=256)]
MAX_SCOPE_ITEMS = 1000
SpeedSource = Literal["personal", "group", "none"]


class SpeedLevelPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: LevelName
    down_mbps: Mbps
    up_mbps: Mbps | None = None


class SpeedLevelResponse(BaseModel):
    id: int
    name: str
    down_mbps: int
    up_mbps: int | None
    users_using: int
    rules_using: int
    created_at: datetime
    updated_at: datetime


class SpeedLevelsResponse(BaseModel):
    levels: list[SpeedLevelResponse]
    max_levels: int


class SpeedScopePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_ids: Annotated[list[NodeId], Field(min_length=1, max_length=MAX_SCOPE_ITEMS)] | None = None
    inbound_tags: Annotated[list[InboundTag], Field(min_length=1, max_length=MAX_SCOPE_ITEMS)] | None = None


class UserSpeedLevelPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level_id: Annotated[int, Field(strict=True, ge=1)] | None
    scope: SpeedScopePayload | None = None


class SpeedScopeResponse(BaseModel):
    node_ids: list[int] | None
    inbound_tags: list[str] | None


class SpeedLevelRef(BaseModel):
    id: int
    name: str


class EffectiveCapResponse(BaseModel):
    down_mbps: int
    up_mbps: int | None
    inbound_tags: list[str]


class NodeCapStateResponse(BaseModel):
    node_id: int
    node_name: str | None
    state: CapState | None
    reason: str | None
    confirmed_at: datetime | None
    uncapped_backends: list[str] | None
    effective: EffectiveCapResponse | None = None
    from_rules: list[int] | None = None
    warnings: list[str] | None = None


class UserSpeedRuleResponse(BaseModel):
    id: int
    name: str
    active_now: bool | None
    active_applied: bool
    next_change_at: datetime | None
    overridden: bool


class UserSpeedResponse(BaseModel):
    username: str
    level: SpeedLevelRef | None
    down_mbps: int | None
    up_mbps: int | None
    cap_revision: int | None
    scope: SpeedScopeResponse | None
    source: SpeedSource
    rules: list[UserSpeedRuleResponse]
    per_node: list[NodeCapStateResponse]
