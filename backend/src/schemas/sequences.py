from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class ActInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    sequence: int = Field(ge=0, le=999)
    target_cd_m2: float = Field(ge=0, le=120)
    step_limit_deg: float = Field(gt=0, le=360)


class SequenceInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=3, max_length=120, pattern=r"^[^/\\]+$")
    curve_run_id: UUID
    start_angle: float = Field(ge=0, le=88)
    acts: list[ActInput] = Field(min_length=1, max_length=1000)


class FixInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    # 控制台回传的领角记录；乱序补回时角度按原领角入账，不由服务端重算。
    angle_deg: float = Field(ge=0, le=88)
    # 定角时实际依据的曲线（通常是领角时的获批曲线）。
    curve_run_id: UUID
    # 领角时控制台面对的当前获批曲线，用于断网/换曲线并存场景的留痕。
    received_curve_run_id: UUID | None = None
    # 控制台实际领角时刻；离线补回时由调用方提供，缺省取服务端入账时刻。
    claimed_at: datetime | None = None


class SwitchCurveInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    curve_run_id: UUID


class SequenceItem(BaseModel):
    id: UUID
    name: str
    active_curve_run_id: UUID
    start_angle: float
    summary: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class ActPlan(BaseModel):
    sequence: int
    target_cd_m2: float
    step_limit_deg: float
    angle: float | None
    curve_run_id: str | None
    status: str
    reason: str | None
    segment_id: int
    turn_delta: float | None
    within_limit: bool | None
    fixed_at: datetime | None
    claimed_at: datetime | None
    request_key: str | None


class SequenceDetail(SequenceItem):
    plan: list[ActPlan]
