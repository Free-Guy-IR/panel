from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, field_validator, model_validator

from app.fork.models.speed_rules import MAX_RULE_GROUPS
from app.fork.speed_schedule import (
    ALWAYS,
    API_DAY_ORDER,
    DEFAULT_ZONE,
    EVERY_DAY,
    Schedule,
    ScheduleError,
    load_zone,
    window_schedule,
)
from app.fork.speed_schemas import SpeedScopePayload, SpeedScopeResponse

MAX_ROW_ID = 2**63 - 1
RuleName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
RowId = Annotated[int, Field(strict=True, ge=1, le=MAX_ROW_ID)]
DayName = Literal["sat", "sun", "mon", "tue", "wed", "thu", "fri"]
ZoneName = Annotated[str, StringConstraints(min_length=1, max_length=64)]
ScheduleMode = Literal["always", "window"]


class SchedulePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: ScheduleMode = ALWAYS
    start: str | None = None
    end: str | None = None
    days: list[DayName] | None = None
    timezone: ZoneName = DEFAULT_ZONE

    @model_validator(mode="after")
    def _consistent(self):
        if load_zone(self.timezone) is None:
            raise ScheduleError(f"the time zone {self.timezone!r} cannot be loaded")
        if self.mode == ALWAYS:
            if self.start is not None or self.end is not None or self.days is not None:
                raise ScheduleError("a rule that always applies takes no start, end or days")
            return self
        if self.start is None or self.end is None:
            raise ScheduleError("a window needs a start and an end as HH:MM")
        self.schedule()
        return self

    def schedule(self) -> Schedule:
        if self.mode == ALWAYS:
            return Schedule(ALWAYS, None, None, EVERY_DAY, self.timezone)
        days = API_DAY_ORDER if self.days is None else self.days
        return window_schedule(self.start, self.end, days, self.timezone)


class RulePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: RuleName
    level_id: RowId
    group_ids: Annotated[list[RowId], Field(min_length=1, max_length=MAX_RULE_GROUPS)]
    scope: SpeedScopePayload | None = None
    schedule: SchedulePayload = Field(default_factory=SchedulePayload)
    enabled: StrictBool = True

    @field_validator("group_ids")
    @classmethod
    def _distinct_groups(cls, group_ids: list[int]) -> list[int]:
        if len(set(group_ids)) != len(group_ids):
            raise ValueError("a group is listed more than once")
        return group_ids

    @field_validator("schedule", mode="before")
    @classmethod
    def _always_when_absent(cls, schedule):
        return {} if schedule is None else schedule


class RuleLevelResponse(BaseModel):
    id: int
    name: str
    down_mbps: int
    up_mbps: int | None


class RuleGroupResponse(BaseModel):
    id: int
    name: str | None


class RuleScheduleResponse(BaseModel):
    mode: ScheduleMode
    start: str | None = None
    end: str | None = None
    days: list[DayName] | None = None
    timezone: str


class RuleWarningResponse(BaseModel):
    kind: str
    rule_id: int | None = None
    node_ids: list[int] | None = None
    tags: list[str] | None = None


class RuleResponse(BaseModel):
    id: int
    name: str
    level: RuleLevelResponse
    groups: list[RuleGroupResponse]
    scope: SpeedScopeResponse | None
    schedule: RuleScheduleResponse
    enabled: bool
    active_now: bool | None
    active_applied: bool
    next_change_at: datetime | None
    next_change_local: datetime | None
    zone_error: str | None
    members: int
    overridden_by_personal: int
    warnings: list[RuleWarningResponse]
    state_revision: int
    created_at: datetime
    updated_at: datetime


class RuleListResponse(BaseModel):
    rules: list[RuleResponse]
    max_rules: int
    panel_time: datetime


class AbsorbRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dry_run: StrictBool


class AbsorbResult(BaseModel):
    matching: int
    differing: int
    rule_active_now: bool
    uncapped_until_window_opens: bool
    moved: int
