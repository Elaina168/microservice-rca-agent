"""Phase 1 诊断引擎、证据溯源与 API 契约的数据模型（Pydantic v2）。"""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

AllowedFile = Literal[
    "task.json",
    "metrics.csv",
    "metrics_raw.csv",
    "logs.csv",
    "logts.csv",
    "log_templates.json",
    "traces.csv",
    "tracets_lat.csv",
    "tracets_err.csv",
]

EvidenceModality = Literal[
    "case_meta",
    "metrics",
    "logs",
    "traces",
    "call_edges",
]

StopReason = Literal[
    "completed",
    "insufficient_evidence",
    "budget_exhausted",
]

FaultType = Literal[
    "cpu",
    "mem",
    "disk",
    "delay",
    "loss",
    "socket",
    "unknown",
]

EventType = Literal[
    "run_started",
    "baseline_initialized",
    "step_planned",
    "tool_called",
    "tool_validation_error",
    "duplicate_call_intercepted",
    "evidence_registered",
    "ranking_updated",
    "citation_intercepted",
    "budget_triggered",
    "run_completed",
    "run_failed",
]


class TimeWindow(BaseModel):
    """观测时间窗口（Unix 秒）。"""

    model_config = ConfigDict(extra="forbid")

    start: int
    end: int
    inject_time: Optional[int] = None

    @model_validator(mode="after")
    def _check_order(self) -> "TimeWindow":
        if self.end <= self.start:
            raise ValueError("结束时间必须大于开始时间")
        return self


class SourceLocator(BaseModel):
    """绑定到单案白名单遥测文件的精确可回查定位信息。"""

    model_config = ConfigDict(extra="forbid")

    file: AllowedFile
    modality: EvidenceModality
    column: Optional[str] = None
    csv_lines: list[int] = Field(default_factory=list)
    trace_id: Optional[str] = None
    span_ids: list[str] = Field(default_factory=list)
    caller: Optional[str] = None
    callee: Optional[str] = None
    operation: Optional[str] = None
    pattern: Optional[str] = None
    zero_match: bool = False


class EvidenceItem(BaseModel):
    """单次工具调用产出的结构化证据索引项。"""

    model_config = ConfigDict(extra="forbid")

    evidence_id: str
    case_id: str
    step: int = Field(ge=0)
    tool_name: str
    service: Optional[str] = None
    time_window: TimeWindow
    locator: SourceLocator
    summary: str
    metrics_snapshot: dict[str, Any] = Field(default_factory=dict)


class BudgetLimits(BaseModel):
    """调查运行的四维硬预算限制。"""

    model_config = ConfigDict(extra="forbid")

    max_steps: int = Field(default=10, ge=1, le=100)
    max_tokens: int = Field(default=32000, ge=100)
    max_cost_usd: float = Field(default=0.50, ge=0.0, allow_inf_nan=False)
    max_duration_s: float = Field(default=180.0, gt=0.0, allow_inf_nan=False)


class RunUsage(BaseModel):
    """运行资源消耗与异常调用统计。"""

    model_config = ConfigDict(extra="forbid")

    steps_used: int = 0
    tool_calls_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    unpriced_model: bool = False
    duration_s: float = 0.0
    duplicate_call_count: int = 0
    invalid_param_count: int = 0
    citation_intercept_count: int = 0


class RankedService(BaseModel):
    """最终报告中的单个候选服务排名项。"""

    model_config = ConfigDict(extra="forbid")

    rank: int = Field(ge=1)
    service: str
    fault_type: FaultType = "unknown"
    confidence: Literal["high", "medium", "low"] = "medium"
    rationale: str
    evidence_ids: list[str] = Field(min_length=1)


class ObservationClaim(BaseModel):
    """支持或反驳某候选服务的观测陈述（必须绑定真实证据）。"""

    model_config = ConfigDict(extra="forbid")

    polarity: Literal["supporting", "refuting", "neutral"]
    service: Optional[str] = None
    statement: str
    evidence_ids: list[str] = Field(min_length=1)


class UnverifiedMechanism(BaseModel):
    """受限于数据缺失或覆盖度而仍待验证的故障机制。"""

    model_config = ConfigDict(extra="forbid")

    service: Optional[str] = None
    mechanism: str
    missing_evidence: str
    evidence_ids: list[str] = Field(default_factory=list)


class RankChange(BaseModel):
    """相对于 BARO 基线排名的位次变化。"""

    model_config = ConfigDict(extra="forbid")

    service: str
    baseline_rank: Optional[int] = None
    final_rank: int
    delta: Optional[int] = None
    direction: Literal["up", "down", "unchanged", "new"]


class FinalReport(BaseModel):
    """路线 B 最终结构化诊断报告（严格三段拆分与强证据约束）。"""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    case_id: str
    route_mode: Literal["route_b_edge_and_service_window"] = "route_b_edge_and_service_window"
    stop_reason: StopReason
    stop_detail: str
    baseline_service_ranks: list[str]
    final_service_ranks: list[str]
    rank_changes: list[RankChange]
    service_rankings: list[RankedService]
    observations: list[ObservationClaim]
    unverified_mechanisms: list[UnverifiedMechanism] = Field(default_factory=list)
    data_coverage_notes: list[str] = Field(default_factory=list)
    citation_intercepts: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_observations(self) -> "FinalReport":
        if self.service_rankings and self.observations:
            return self
        if self.stop_reason == "budget_exhausted" and not self.service_rankings and not self.observations:
            return self
        raise ValueError("报告必须包含服务排名和有证据的观测")


class InvestigationEvent(BaseModel):
    """调查过程中产生并持久化的结构化事件（同时用于 SSE 推送与历史回放）。"""

    model_config = ConfigDict(extra="forbid")

    seq: int = Field(ge=1)
    run_id: str
    case_id: str
    timestamp: str
    event_type: EventType
    step: int = Field(ge=0)
    payload: dict[str, Any] = Field(default_factory=dict)


class RawEvidenceSlice(BaseModel):
    """按 evidence_id 回查得到的单案原始遥测片段。"""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    case_id: str
    evidence: EvidenceItem
    raw_file: AllowedFile
    records: list[dict[str, Any]] = Field(default_factory=list)
    window_stats: dict[str, Any] = Field(default_factory=dict)
    note: Optional[str] = None


class RunRecord(BaseModel):
    """单次诊断运行的元数据记录。"""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    case_id: str
    mode: Literal["live", "replay"] = "live"
    status: Literal["running", "completed", "failed"] = "running"
    stop_reason: Optional[StopReason] = None
    stop_detail: Optional[str] = None
    model: str
    budgets: BudgetLimits
    usage: RunUsage = Field(default_factory=RunUsage)
    created_at: str
    completed_at: Optional[str] = None
    error_message: Optional[str] = None
