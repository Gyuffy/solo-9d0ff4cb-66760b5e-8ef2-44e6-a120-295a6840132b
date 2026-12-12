"""Pydantic 请求/响应契约（FastAPI /docs 据此生成试查表单）。"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator


# ---------------------------------------------------------------------------
# 录入
# ---------------------------------------------------------------------------
class TrayIn(BaseModel):
    """一盘面团的录入参数。"""

    tray_no: int | None = Field(
        default=None, ge=1, le=1_000_000, description="盘号；留空则按录入顺序自动编号"
    )
    earliest_minute: int = Field(ge=0, le=1_000_000, description="最早进炉分钟（含）")
    latest_minute: int = Field(ge=0, le=1_000_000, description="最晚进炉分钟（含）")
    duration_minute: int = Field(ge=1, le=1_000_000, description="烤制时长（分钟）")

    @model_validator(mode="after")
    def _window_order(self) -> "TrayIn":
        if self.latest_minute < self.earliest_minute:
            raise ValueError("最晚进炉分钟不能早于最早进炉分钟")
        return self


class PlanCreate(BaseModel):
    """创建一份进炉核对计划：炉位数 + 至多 10 盘。"""

    name: str | None = Field(default=None, max_length=120, description="可选备注名称")
    capacity: int = Field(ge=1, le=100, description="炉位数（每炉最多盘数）")
    trays: list[TrayIn] = Field(min_length=1, max_length=10, description="至多 10 盘面团")

    @model_validator(mode="after")
    def _unique_tray_no(self) -> "PlanCreate":
        numbers = [t.tray_no for t in self.trays if t.tray_no is not None]
        if len(numbers) != len(set(numbers)):
            raise ValueError("同一计划内 tray_no（盘号）必须唯一")
        return self


# ---------------------------------------------------------------------------
# 状态输出
# ---------------------------------------------------------------------------
class TrayOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tray_no: int
    earliest_minute: int
    latest_minute: int
    duration_minute: int
    status: str = Field(description="pending=候选未进炉；loaded=已确认进炉")


class BatchOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    seq: int
    entry_minute: int
    duration_minute: int
    occupied_until: int = Field(description="占用截止分钟 = 实际进炉 + 烤制时长")
    tray_ids: list[int]
    tray_nos: list[int]
    created_at: datetime


class PlanOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str | None
    capacity: int
    created_at: datetime
    oven_free_at: int = Field(description="当前烤箱空闲时刻（上一炉占用截止；无炉次为 0）")
    remaining_count: int
    loaded_count: int
    trays: list[TrayOut]
    batches: list[BatchOut]


# ---------------------------------------------------------------------------
# 试查（建议组合）
# ---------------------------------------------------------------------------
class SuggestRequest(BaseModel):
    minute: int = Field(ge=0, le=1_000_000, description="指定的核对分钟（当前时刻）")


class CombinationOut(BaseModel):
    tray_ids: list[int]
    tray_nos: list[int]
    duration_minute: int
    size: int
    entry_minute: int = Field(description="该组合的进炉分钟（= 查询分钟或最早开炉分钟）")
    occupied_until: int


class SuggestResponse(BaseModel):
    plan_id: int
    minute: int
    oven_free_at: int
    oven_busy: bool
    remaining_count: int
    combinations: list[CombinationOut]
    combination_count: int
    earliest_start_minute: int | None = Field(
        description="眼下无组合时，最早可安全开炉的分钟；彻底无解为 null"
    )
    earliest_combination: CombinationOut | None
    feasible_from_minute: bool = Field(
        description="从指定分钟向前看，余盘是否存在任何可行安排"
    )
    message: str


# ---------------------------------------------------------------------------
# 确认进炉
# ---------------------------------------------------------------------------
class ConfirmRequest(BaseModel):
    """确认一炉。可用盘号或内部 id 指定组合，二者至少给一个。"""

    tray_nos: list[int] | None = Field(default=None, min_length=1, max_length=10)
    tray_ids: list[int] | None = Field(default=None, min_length=1, max_length=10)
    actual_entry_minute: int = Field(ge=0, le=1_000_000, description="实际进炉分钟")

    @model_validator(mode="after")
    def _at_least_one_selector(self) -> "ConfirmRequest":
        if not self.tray_nos and not self.tray_ids:
            raise ValueError("必须提供 tray_nos 或 tray_ids 来指定本炉盘")
        return self


class ConfirmResponse(BaseModel):
    ok: bool
    message: str
    batch: BatchOut
    plan: PlanOut


# ---------------------------------------------------------------------------
# 完整排程预览
# ---------------------------------------------------------------------------
class ScheduleItem(BaseModel):
    seq: int
    tray_ids: list[int]
    tray_nos: list[int]
    entry_minute: int
    duration_minute: int
    occupied_until: int


class ScheduleResponse(BaseModel):
    plan_id: int
    feasible: bool
    oven_free_at: int
    schedule: list[ScheduleItem]
    message: str
