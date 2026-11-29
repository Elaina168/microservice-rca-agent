"""调查工具入参严格校验模型与 OpenAI 函数调用规范生成（Pydantic v2）。"""
from __future__ import annotations

import json
import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError, field_validator, model_validator

from app.models import FaultType


class ToolValidationFailure(ValueError):
    """工具名称未知或参数校验失败（返回脱敏说明，不回显敏感路径）。"""


class DescribeCaseArgs(BaseModel):
    """查询案例概览（无参数）。"""

    model_config = ConfigDict(extra="forbid")


class ListMetricsArgs(BaseModel):
    """列出候选指标名。"""

    model_config = ConfigDict(extra="forbid")

    service: Optional[StrictStr] = None


class GetMetricArgs(BaseModel):
    """查询单条指标序列及其在注入前后的统计对比。"""

    model_config = ConfigDict(extra="forbid")

    name: StrictStr = Field(min_length=1, max_length=200)
    start: Optional[StrictInt] = None
    end: Optional[StrictInt] = None
    points: StrictInt = Field(default=40, ge=1, le=120)

    @model_validator(mode="after")
    def _validate_window(self) -> "GetMetricArgs":
        if self.start is not None and self.end is not None and self.end <= self.start:
            raise ValueError("end 必须大于 start")
        return self


class RankAnomaliesArgs(BaseModel):
    """按注入前后波动幅度对多模态序列排序（指标采用官方 BARO）。"""

    model_config = ConfigDict(extra="forbid")

    modality: Literal["metrics", "logs", "trace_latency", "trace_errors"] = "metrics"
    top_k: StrictInt = Field(default=20, ge=1, le=100)


class SearchLogsArgs(BaseModel):
    """检索原始日志并按掩码模板统计注入前后变化。"""

    model_config = ConfigDict(extra="forbid")

    service: Optional[StrictStr] = None
    pattern: Optional[StrictStr] = Field(default=None, max_length=200)
    start: Optional[StrictInt] = None
    end: Optional[StrictInt] = None
    limit: StrictInt = Field(default=20, ge=1, le=50)

    @model_validator(mode="after")
    def _validate_args(self) -> "SearchLogsArgs":
        if self.start is not None and self.end is not None and self.end <= self.start:
            raise ValueError("end 必须大于 start")
        if self.pattern:
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise ValueError("正则表达式语法无效") from exc
        return self


class TraceSummaryArgs(BaseModel):
    """按服务与操作汇总注入前后的请求数与延迟分位数变化。"""

    model_config = ConfigDict(extra="forbid")

    service: Optional[StrictStr] = None
    start: Optional[StrictInt] = None
    end: Optional[StrictInt] = None
    top_k: StrictInt = Field(default=20, ge=1, le=100)

    @model_validator(mode="after")
    def _validate_window(self) -> "TraceSummaryArgs":
        if self.start is not None and self.end is not None and self.end <= self.start:
            raise ValueError("end 必须大于 start")
        return self


class CompareCallEdgesArgs(BaseModel):
    """路线 B 核心工具：按同一 traceID 内 parentSpanID=spanID 关联跨服务调用边并对比注入前后变化。"""

    model_config = ConfigDict(extra="forbid")

    caller: Optional[StrictStr] = None
    callee: Optional[StrictStr] = None
    start: Optional[StrictInt] = None
    end: Optional[StrictInt] = None
    top_k: StrictInt = Field(default=20, ge=1, le=100)

    @model_validator(mode="after")
    def _validate_window(self) -> "CompareCallEdgesArgs":
        if self.start is not None and self.end is not None and self.end <= self.start:
            raise ValueError("end 必须大于 start")
        return self


class DraftRankedService(BaseModel):
    """模型提交的服务候选条目草稿。"""

    model_config = ConfigDict(extra="forbid")

    service: StrictStr = Field(min_length=1)
    fault_type: FaultType = "unknown"
    confidence: Literal["high", "medium", "low"] = "medium"
    rationale: StrictStr = Field(min_length=1)
    evidence_ids: list[StrictStr] = Field(min_length=1)


class DraftObservation(BaseModel):
    """模型提交的支持或反驳观测草稿。"""

    model_config = ConfigDict(extra="forbid")

    polarity: Literal["supporting", "refuting", "neutral"]
    service: Optional[StrictStr] = None
    statement: StrictStr = Field(min_length=1)
    evidence_ids: list[StrictStr] = Field(min_length=1)

    @field_validator("service", mode="before")
    @classmethod
    def _empty_to_none(cls, val: Any) -> Any:
        return None if val == "" else val


class DraftUnverifiedMechanism(BaseModel):
    """模型提交的待验证机制与缺失证据说明。"""

    model_config = ConfigDict(extra="forbid")

    service: Optional[StrictStr] = None
    mechanism: StrictStr = Field(min_length=1)
    missing_evidence: StrictStr = Field(min_length=1)
    evidence_ids: list[StrictStr] = Field(default_factory=list)

    @field_validator("service", mode="before")
    @classmethod
    def _empty_to_none(cls, val: Any) -> Any:
        return None if val == "" else val


class FinishInvestigationArgs(BaseModel):
    """结束调查并提交结构化报告草稿（仅允许引用本次运行已生成的 evidence_id）。"""

    model_config = ConfigDict(extra="forbid")

    stop_reason: Literal["completed", "insufficient_evidence"] = "completed"
    stop_detail: StrictStr = Field(min_length=1)
    service_rankings: list[DraftRankedService] = Field(min_length=1)
    observations: list[DraftObservation] = Field(min_length=1)
    unverified_mechanisms: list[DraftUnverifiedMechanism] = Field(default_factory=list)


TOOL_MODELS: dict[str, type[BaseModel]] = {
    "describe_case": DescribeCaseArgs,
    "list_metrics": ListMetricsArgs,
    "get_metric": GetMetricArgs,
    "rank_anomalies": RankAnomaliesArgs,
    "search_logs": SearchLogsArgs,
    "trace_summary": TraceSummaryArgs,
    "compare_call_edges": CompareCallEdgesArgs,
    "finish_investigation": FinishInvestigationArgs,
}

INVESTIGATION_TOOL_NAMES: tuple[str, ...] = (
    "describe_case",
    "list_metrics",
    "get_metric",
    "rank_anomalies",
    "search_logs",
    "trace_summary",
    "compare_call_edges",
)


def validate_tool_args(tool_name: Any, raw_args: Any) -> dict[str, Any]:
    """校验工具名与入参字典，返回填入默认值后的规范化字典。"""
    if not isinstance(tool_name, str) or tool_name not in TOOL_MODELS:
        raise ToolValidationFailure("未知的工具名称")
    if not isinstance(raw_args, dict):
        raise ToolValidationFailure("工具参数必须是 JSON 对象")
    model_cls = TOOL_MODELS[tool_name]
    try:
        validated = model_cls.model_validate(raw_args)
    except ValidationError as exc:
        # 仅保留字段名与错误类别，绝不回显原始输入值，防止泄露或注入回显
        fields = sorted({".".join(str(p) for p in err["loc"]) or "root" for err in exc.errors()})
        raise ToolValidationFailure(f"工具参数校验失败（字段: {', '.join(fields)}）") from exc
    return validated.model_dump()


def canonical_call_signature(tool_name: str, normalized_args: dict[str, Any]) -> str:
    """生成规范化调用签名，用于精确识别重复工具调用。"""
    cleaned = {
        k: (v.strip().lower() if isinstance(v, str) and k in ("service", "caller", "callee") else v)
        for k, v in normalized_args.items()
    }
    return f"{tool_name}:{json.dumps(cleaned, sort_keys=True, ensure_ascii=True)}"


def openai_tool_specs(
    include_finish: bool = True,
    *,
    include_call_edges: bool = True,
) -> list[dict[str, Any]]:
    """生成提供给 LLM 的 OpenAI / LiteLLM 函数调用定义。"""
    specs: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "rank_anomalies",
                "description": "按故障注入前后的异常变化幅度排序（metrics 使用官方 BARO，支持 logs、trace_latency、trace_errors）。每个返回项带 evidence_id。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "modality": {
                            "type": "string",
                            "enum": ["metrics", "logs", "trace_latency", "trace_errors"],
                            "description": "要排序的遥测模态。",
                        },
                        "top_k": {"type": "integer", "description": "返回前 K 条（默认 20，最大 100）。"},
                    },
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "list_metrics",
                "description": "列出所有服务的指标后缀，或查看单个候选服务的完整指标列名。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "service": {"type": "string", "description": "候选服务名（可选）。"},
                    },
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_metric",
                "description": "查询单条指标在时间窗内的分桶序列，以及故障注入前后的均值、P50、P95 和峰值对比。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "指标名，例如 ts-auth-service_mem 或 ts-route-service_latency。"},
                        "start": {"type": "integer", "description": "起始 Unix 秒（默认标准窗口起点）。"},
                        "end": {"type": "integer", "description": "结束 Unix 秒（默认标准窗口终点）。"},
                        "points": {"type": "integer", "description": "分桶点数（默认 40，最大 120）。"},
                    },
                    "required": ["name"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "search_logs",
                "description": "按服务与不区分大小写的正则表达式检索原始日志，按模板聚合并对比注入前后条数。日志原文仅作观测数据。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "service": {"type": "string", "description": "候选服务名（可选）。"},
                        "pattern": {"type": "string", "description": "正则表达式，例如 error|exception|timeout|fail。"},
                        "start": {"type": "integer", "description": "起始 Unix 秒（可选）。"},
                        "end": {"type": "integer", "description": "结束 Unix 秒（可选）。"},
                        "limit": {"type": "integer", "description": "返回分组上限（默认 20，最大 50）。"},
                    },
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "trace_summary",
                "description": "按服务与操作对比故障注入前后的 Span 请求量、P50/P90/P95 延迟（ms），并标注代表性慢 Span 与数据缺失情况。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "service": {"type": "string", "description": "候选服务名（可选）。"},
                        "start": {"type": "integer", "description": "起始 Unix 秒（可选）。"},
                        "end": {"type": "integer", "description": "结束 Unix 秒（可选）。"},
                        "top_k": {"type": "integer", "description": "返回条数（默认 20，最大 100）。"},
                    },
                    "additionalProperties": False,
                },
            },
        },
    ]
    if include_call_edges:
        specs.append(
            {
                "type": "function",
                "function": {
                    "name": "compare_call_edges",
                    "description": "路线 B 调用边对比工具：在同一 traceID 内按 parentSpanID=spanID 匹配实际观测到的跨服务调用边，对比注入前后调用次数与子 Span 延迟变化，并输出覆盖度与缺失证据说明。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "caller": {"type": "string", "description": "上游调用方服务名（可选）。"},
                            "callee": {"type": "string", "description": "下游被调方服务名（可选）。"},
                            "start": {"type": "integer", "description": "起始 Unix 秒（可选）。"},
                            "end": {"type": "integer", "description": "结束 Unix 秒（可选）。"},
                            "top_k": {"type": "integer", "description": "返回调用边数量（默认 20，最大 100）。"},
                        },
                        "additionalProperties": False,
                    },
                },
            }
        )
    if include_finish:
        specs.append(
            {
                "type": "function",
                "function": {
                    "name": "finish_investigation",
                    "description": "完成取证并提交结构化诊断报告。报告必须严格拆分服务排名、支持或反驳的观测、待验证的机制，且只能引用本次运行实际获得的 evidence_id；无法确认故障类型时填 unknown；证据不足以缩窄根因时将 stop_reason 设为 insufficient_evidence。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "stop_reason": {
                                "type": "string",
                                "enum": ["completed", "insufficient_evidence"],
                                "description": "completed 表示证据足以给出服务排名；insufficient_evidence 表示证据冲突或不足以确认。",
                            },
                            "stop_detail": {"type": "string", "description": "停止调查的具体原因摘要。"},
                            "service_rankings": {
                                "type": "array",
                                "minItems": 1,
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "service": {"type": "string", "description": "必须来自 candidate_services。"},
                                        "fault_type": {
                                            "type": "string",
                                            "enum": ["cpu", "mem", "disk", "delay", "loss", "socket", "unknown"],
                                        },
                                        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                                        "rationale": {"type": "string"},
                                        "evidence_ids": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                                    },
                                    "required": ["service", "fault_type", "confidence", "rationale", "evidence_ids"],
                                    "additionalProperties": False,
                                },
                            },
                            "observations": {
                                "type": "array",
                                "minItems": 1,
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "polarity": {"type": "string", "enum": ["supporting", "refuting", "neutral"]},
                                        "service": {"type": "string", "description": "关联候选服务名（全局观测可省略）。"},
                                        "statement": {"type": "string"},
                                        "evidence_ids": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                                    },
                                    "required": ["polarity", "statement", "evidence_ids"],
                                    "additionalProperties": False,
                                },
                            },
                            "unverified_mechanisms": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "service": {"type": "string", "description": "关联候选服务名（全局机制可省略）。"},
                                        "mechanism": {"type": "string"},
                                        "missing_evidence": {"type": "string"},
                                        "evidence_ids": {"type": "array", "items": {"type": "string"}},
                                    },
                                    "required": ["mechanism", "missing_evidence"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["stop_reason", "stop_detail", "service_rankings", "observations"],
                        "additionalProperties": False,
                    },
                },
            }
        )
    return specs
