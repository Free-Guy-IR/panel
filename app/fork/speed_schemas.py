from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.fork.models.speed import MAX_LEVEL_MBPS, CapState

LevelName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Mbps = Annotated[int, Field(strict=True, ge=1, le=MAX_LEVEL_MBPS)]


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
    created_at: datetime
    updated_at: datetime


class SpeedLevelsResponse(BaseModel):
    levels: list[SpeedLevelResponse]
    max_levels: int


class UserSpeedLevelPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level_id: Annotated[int, Field(strict=True, ge=1)] | None


class SpeedLevelRef(BaseModel):
    id: int
    name: str


class NodeCapStateResponse(BaseModel):
    node_id: int
    node_name: str
    state: CapState
    reason: str | None
    confirmed_at: datetime | None
    uncapped_backends: list[str]


class UserSpeedResponse(BaseModel):
    username: str
    level: SpeedLevelRef | None
    down_mbps: int | None
    up_mbps: int | None
    cap_revision: int | None
    per_node: list[NodeCapStateResponse]
