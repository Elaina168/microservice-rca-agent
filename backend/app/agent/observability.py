"""Langfuse 诊断轨迹观测适配器（未配置密钥时零开销 No-op）。"""
from __future__ import annotations

from dataclasses import dataclass, field
import logging
from typing import Any, Optional, Protocol

from app.models import BudgetLimits, FinalReport, InvestigationEvent, RunUsage

logger = logging.getLogger(__name__)


class TraceObserver(Protocol):
    """诊断运行全链路观测器接口。"""

    enabled: bool

    def start_run(
        self,
        *,
        run_id: str,
        case_id: str,
        model: str,
        mode: str,
        budgets: BudgetLimits,
    ) -> None:
        ...

    def on_event(self, event: InvestigationEvent) -> None:
        ...

    def finish_run(
        self,
        *,
        run_id: str,
        status: str,
        report: Optional[FinalReport] = None,
        usage: Optional[RunUsage] = None,
        error: Optional[str] = None,
    ) -> None:
        ...


class NoopTraceObserver:
    """未配置 Langfuse 凭据时的零开销空实现。"""

    enabled: bool = False

    def start_run(
        self,
        *,
        run_id: str,
        case_id: str,
        model: str,
        mode: str,
        budgets: BudgetLimits,
    ) -> None:
        return None

    def on_event(self, event: InvestigationEvent) -> None:
        return None

    def finish_run(
        self,
        *,
        run_id: str,
        status: str,
        report: Optional[FinalReport] = None,
        usage: Optional[RunUsage] = None,
        error: Optional[str] = None,
    ) -> None:
        return None


@dataclass
class _RunTraceState:
    trace: Any
    model: str
    tags: set[str] = field(default_factory=set)
    duplicate_calls: int = 0
    invalid_params: int = 0
    citation_intercepts: int = 0
    budget_triggered: bool = False


class LangfuseTraceObserver:
    """将诊断事件流映射为 Langfuse Trace / Generation / Tool Span 与失败归因标签。

    所有外部 SDK 调用均做异常隔离，确保观测后端不可用时绝不中断主诊断流程。
    """

    enabled: bool = True

    def __init__(self, client: Any) -> None:
        self._client = client
        self._runs: dict[str, _RunTraceState] = {}

    def start_run(
        self,
        *,
        run_id: str,
        case_id: str,
        model: str,
        mode: str,
        budgets: BudgetLimits,
    ) -> None:
        try:
            trace = self._client.trace(
                id=run_id,
                name="rca_investigation",
                metadata={
                    "run_id": run_id,
                    "case_id": case_id,
                    "model": model,
                    "mode": mode,
                    "budgets": budgets.model_dump(),
                },
                tags=[f"mode:{mode}", f"case:{case_id}"],
            )
            self._runs[run_id] = _RunTraceState(trace=trace, model=model, tags={f"mode:{mode}"})
        except Exception as exc:  # pragma: no cover - defensive logging
            logger.warning("Langfuse start_run 忽略异常: %s", exc)

    def on_event(self, event: InvestigationEvent) -> None:
        state = self._runs.get(event.run_id)
        if state is None:
            return
        payload = event.payload or {}
        try:
            if event.event_type == "step_planned":
                usage_data: dict[str, Any] = {}
                if "input_tokens" in payload or "output_tokens" in payload:
                    usage_data = {
                        "input": int(payload.get("input_tokens") or 0),
                        "output": int(payload.get("output_tokens") or 0),
                    }
                    if payload.get("cost_usd") is not None:
                        usage_data["total_cost"] = float(payload["cost_usd"])
                state.trace.generation(
                    name=f"step_{event.step}_plan",
                    model=str(payload.get("model") or state.model),
                    output={
                        "planned_tools": payload.get("planned_tools") or [],
                        "thought_preview": str(payload.get("thought") or "")[:300],
                    },
                    usage=usage_data or None,
                    metadata={"step": event.step, "seq": event.seq},
                )
            elif event.event_type == "tool_called":
                tool_name = str(payload.get("tool_name") or payload.get("tool") or "unknown")
                state.trace.span(
                    name=f"tool:{tool_name}",
                    input=payload.get("arguments") or payload.get("args") or {},
                    output={
                        "ok": payload.get("ok", True),
                        "evidence_ids": payload.get("new_evidence_ids") or [],
                        "truncated": bool(payload.get("truncated", False)),
                    },
                    metadata={
                        "step": event.step,
                        "seq": event.seq,
                        "duration_ms": payload.get("duration_ms"),
                    },
                )
            elif event.event_type == "duplicate_call_intercepted":
                state.duplicate_calls += 1
                state.tags.add("guardrail:duplicate_call")
                state.trace.event(name="duplicate_call_intercepted", metadata=payload)
            elif event.event_type == "tool_validation_error":
                state.invalid_params += 1
                state.tags.add("guardrail:invalid_tool_params")
                state.trace.event(name="tool_validation_error", metadata=payload)
            elif event.event_type == "citation_intercepted":
                state.citation_intercepts += 1
                state.tags.add("guardrail:citation_intercepted")
                state.trace.event(name="citation_intercepted", metadata=payload)
            elif event.event_type == "budget_triggered":
                state.budget_triggered = True
                state.tags.add("guardrail:budget_exhausted")
                state.trace.event(name="budget_triggered", metadata=payload)
        except Exception as exc:  # pragma: no cover - defensive logging
            logger.warning("Langfuse on_event 忽略异常: %s", exc)

    def finish_run(
        self,
        *,
        run_id: str,
        status: str,
        report: Optional[FinalReport] = None,
        usage: Optional[RunUsage] = None,
        error: Optional[str] = None,
    ) -> None:
        state = self._runs.pop(run_id, None)
        if state is None:
            return
        try:
            state.tags.add(f"status:{status}")
            if report is not None:
                state.tags.add(f"stop_reason:{report.stop_reason}")
            if error:
                state.tags.add("failure:runtime_error")
            output_payload: dict[str, Any] = {
                "status": status,
                "duplicate_calls": state.duplicate_calls,
                "invalid_params": state.invalid_params,
                "citation_intercepts": state.citation_intercepts,
                "budget_triggered": state.budget_triggered,
            }
            if report is not None:
                output_payload["stop_reason"] = report.stop_reason
                output_payload["top_services"] = report.final_service_ranks[:5]
                if report.service_rankings:
                    output_payload["top_fault_type"] = report.service_rankings[0].fault_type
            if usage is not None:
                output_payload["usage"] = usage.model_dump()
            if error:
                output_payload["error"] = error[:300]

            if hasattr(state.trace, "update"):
                state.trace.update(
                    output=output_payload,
                    tags=sorted(state.tags),
                )
            if hasattr(self._client, "flush"):
                self._client.flush()
        except Exception as exc:  # pragma: no cover - defensive logging
            logger.warning("Langfuse finish_run 忽略异常: %s", exc)


def create_trace_observer(
    *,
    public_key: Optional[str],
    secret_key: Optional[str],
    host: Optional[str] = None,
    client: Any = None,
) -> TraceObserver:
    """根据配置构建 Langfuse 观测器；未配置密钥时返回零开销 NoopTraceObserver。"""
    if client is not None:
        return LangfuseTraceObserver(client)
    if not public_key or not secret_key:
        return NoopTraceObserver()
    try:
        from langfuse import Langfuse  # type: ignore[import-not-found]
    except ImportError:
        logger.warning("检测到 LANGFUSE 密钥但未安装 langfuse 包，自动降级为 No-op 观测器")
        return NoopTraceObserver()
    kwargs: dict[str, Any] = {"public_key": public_key, "secret_key": secret_key}
    if host:
        kwargs["host"] = host
    return LangfuseTraceObserver(Langfuse(**kwargs))
