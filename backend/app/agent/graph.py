"""基于 LangGraph StateGraph 的可回放诊断调查状态机。"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import time
from typing import Any, Callable, Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.agent.llm import ChatModel, CompletionBudget, LLMToolCall, ModelBudgetError, ModelResponseError
from app.agent.prompts import (
    ROUTE_B_NO_CALL_EDGES_SYSTEM_PROMPT,
    ROUTE_B_SYSTEM_PROMPT,
    build_initial_user_message,
    build_status_reminder,
)
from app.agent.validator import build_validated_final_report, validate_report_citations
from app.models import (
    BudgetLimits,
    EventType,
    EvidenceItem,
    FinalReport,
    InvestigationEvent,
    RunUsage,
    StopReason,
    TimeWindow,
)
from app.tools.evidence_builder import register_tool_evidence
from app.tools.sandbox import CaseSandboxSession, truncate_tool_result
from app.tools.schemas import (
    ToolValidationFailure,
    canonical_call_signature,
    openai_tool_specs,
    validate_tool_args,
)

EventSink = Callable[[InvestigationEvent], None]
EvidenceSink = Callable[[list[EvidenceItem]], None]
ClockFn = Callable[[], float]


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class InvestigationState(TypedDict):
    """LangGraph 状态机共享上下文字典。"""

    run_id: str
    case_id: str
    step: int
    case_meta: dict[str, Any]
    default_window: TimeWindow
    candidate_services: list[str]
    baseline_service_ranks: list[str]
    working_service_ranks: list[str]
    service_evidence_scores: dict[str, float]
    messages: list[dict[str, Any]]
    planned_tool_calls: list[LLMToolCall]
    evidence_map: dict[str, EvidenceItem]
    next_evidence_seq: int
    executed_signatures: dict[str, list[str]]
    data_coverage_notes: list[str]
    citation_intercepts: list[str]
    citation_retry_used: bool
    consecutive_duplicates: int
    consecutive_invalid: int
    usage: RunUsage
    should_stop: bool
    stop_reason: Optional[StopReason]
    stop_detail: str
    draft_submission: Optional[dict[str, Any]]
    final_report: Optional[FinalReport]


class InvestigationRunner:
    """编译并驱动 LangGraph 五节点诊断循环：
    init_baseline -> plan_next_step -> execute_tools -> update_hypotheses -> finalize_report
    """

    def __init__(
        self,
        *,
        chat_model: ChatModel,
        budgets: BudgetLimits,
        runtime: Optional[str] = None,
        wsl_distro: Optional[str] = None,
        sandbox_timeout_s: int = 180,
        tool_max_chars: int = 6000,
        event_sink: Optional[EventSink] = None,
        evidence_sink: Optional[EvidenceSink] = None,
        clock: ClockFn = time.monotonic,
        enable_call_edges: bool = True,
    ) -> None:
        self.chat_model = chat_model
        self.budgets = budgets
        self.runtime = runtime
        self.wsl_distro = wsl_distro
        self.sandbox_timeout_s = sandbox_timeout_s
        self.tool_max_chars = tool_max_chars
        self.event_sink = event_sink
        self.evidence_sink = evidence_sink
        self.clock = clock
        self.enable_call_edges = enable_call_edges

    def run(
        self,
        *,
        run_id: str,
        case_dir: Path,
    ) -> tuple[FinalReport, list[InvestigationEvent], dict[str, EvidenceItem], RunUsage]:
        """在独立只读沙箱会话内执行一次完整的单案调查并返回报告、事件流、证据表和消耗统计。"""
        events: list[InvestigationEvent] = []
        started_at = self.clock()
        case_id = Path(case_dir).name

        def _emit(event_type: EventType, step: int, payload: dict[str, Any]) -> None:
            evt = InvestigationEvent(
                seq=len(events) + 1,
                run_id=run_id,
                case_id=case_id,
                timestamp=_utc_iso(),
                event_type=event_type,
                step=step,
                payload=payload,
            )
            events.append(evt)
            if self.event_sink is not None:
                self.event_sink(evt)

        def _elapsed() -> float:
            return round(max(0.0, self.clock() - started_at), 3)

        def _check_budget(usage: RunUsage, *, check_steps: bool) -> Optional[str]:
            usage.duration_s = _elapsed()
            if usage.duration_s >= self.budgets.max_duration_s:
                return f"达到耗时硬预算上限 ({usage.duration_s:.2f}s >= {self.budgets.max_duration_s:.2f}s)"
            if usage.total_tokens >= self.budgets.max_tokens:
                return f"达到 Token 硬预算上限 ({usage.total_tokens} >= {self.budgets.max_tokens})"
            if usage.unpriced_model:
                return "费用硬预算无法核验，模型未返回可计费的用量"
            if usage.cost_usd >= self.budgets.max_cost_usd:
                return f"达到费用硬预算上限 (${usage.cost_usd:.6f} >= ${self.budgets.max_cost_usd:.6f})"
            if check_steps and usage.steps_used >= self.budgets.max_steps:
                return f"达到步数硬预算上限 ({usage.steps_used} >= {self.budgets.max_steps})"
            return None

        def _stop_for_budget(step: int, usage: RunUsage, detail: str) -> dict[str, Any]:
            usage.duration_s = _elapsed()
            _emit("budget_triggered", step, {"reason": detail})
            return {
                "usage": usage,
                "should_stop": True,
                "stop_reason": "budget_exhausted",
                "stop_detail": detail,
            }

        with CaseSandboxSession(
            case_dir,
            runtime=self.runtime,
            wsl_distro=self.wsl_distro,
            timeout_s=self.sandbox_timeout_s,
            max_chars=self.tool_max_chars,
        ) as sandbox:
            def _query(tool: str, args: dict[str, Any], *, truncate: bool = True) -> dict[str, Any]:
                remaining = self.budgets.max_duration_s - (self.clock() - started_at)
                if remaining <= 0:
                    raise ModelBudgetError("达到耗时硬预算上限，停止沙箱查询")
                try:
                    return sandbox.call_tool(tool, args, timeout_s=remaining, truncate=truncate)
                except TimeoutError as exc:
                    if remaining > self.sandbox_timeout_s and self.clock() - started_at < self.budgets.max_duration_s:
                        raise
                    raise ModelBudgetError("达到耗时硬预算上限，沙箱查询已停止") from exc

            # --- 节点 1：基线候选初始化 ---
            def init_baseline(state: InvestigationState) -> dict[str, Any]:
                usage = state["usage"].model_copy(deep=True)
                _emit(
                    "run_started",
                    0,
                    {"model": self.chat_model.model_name, "budgets": self.budgets.model_dump()},
                )

                try:
                    raw_desc = _query("describe_case", {}, truncate=False)
                except ModelBudgetError as exc:
                    return _stop_for_budget(0, usage, str(exc))
                if "error" in raw_desc:
                    raise RuntimeError(f"初始化读取案例元数据失败: {raw_desc['error']}")
                usage.tool_calls_count += 1

                win = TimeWindow(
                    start=int(raw_desc["standard_window"]["start"]),
                    end=int(raw_desc["standard_window"]["end"]),
                    inject_time=int(raw_desc["inject_time"]),
                )
                evidence_map: dict[str, EvidenceItem] = {}
                seq = state["next_evidence_seq"]

                desc_enriched, desc_evs, seq = register_tool_evidence(
                    case_id=case_id,
                    step=0,
                    tool_name="describe_case",
                    tool_result=raw_desc,
                    default_window=win,
                    next_seq=seq,
                )
                for ev in desc_evs:
                    evidence_map[ev.evidence_id] = ev
                if self.evidence_sink is not None:
                    self.evidence_sink(desc_evs)

                candidates = list(desc_enriched["candidate_services"])
                baseline_ranks: list[str] = []
                baro_enriched: dict[str, Any] = {"ranked": [], "service_ranks": []}
                baro_evs: list[EvidenceItem] = []
                baseline_deadline = None
                try:
                    raw_baro = _query("rank_anomalies", {"modality": "metrics", "top_k": 20}, truncate=False)
                except ModelBudgetError as exc:
                    baseline_deadline = str(exc)
                else:
                    usage.tool_calls_count += 1
                    if "error" in raw_baro:
                        raise RuntimeError(f"BARO 基线初始化失败: {raw_baro['error']}")
                    baseline_ranks = raw_baro["service_ranks"]
                    raw_baro["service_ranks"] = baseline_ranks[:20]
                    baro_enriched, baro_evs, seq = register_tool_evidence(
                        case_id=case_id,
                        step=0,
                        tool_name="rank_anomalies",
                        tool_result=truncate_tool_result(raw_baro, max_chars=self.tool_max_chars),
                        default_window=win,
                        next_seq=seq,
                    )
                    for ev in baro_evs:
                        evidence_map[ev.evidence_id] = ev
                    if self.evidence_sink is not None and baro_evs:
                        self.evidence_sink(baro_evs)

                working_seeds = [svc for svc in baseline_ranks if svc in candidates]
                scores = {
                    svc: round(max(1.0, 20.0 - idx), 2)
                    for idx, svc in enumerate(working_seeds[:20])
                }
                init_sigs = {
                    canonical_call_signature("describe_case", {}): [e.evidence_id for e in desc_evs],
                    canonical_call_signature("rank_anomalies", {"modality": "metrics", "top_k": 20}): [
                        e.evidence_id for e in baro_evs
                    ],
                }

                _emit(
                    "baseline_initialized",
                    0,
                    {
                        "inject_time": win.inject_time,
                        "standard_window": win.model_dump(),
                        "baseline_top_services": baseline_ranks[:10],
                        "registered_evidence_ids": list(evidence_map.keys()),
                    },
                )

                sys_prompt = (
                    ROUTE_B_SYSTEM_PROMPT
                    if self.enable_call_edges
                    else ROUTE_B_NO_CALL_EDGES_SYSTEM_PROMPT
                )
                messages = [
                    {"role": "system", "content": sys_prompt},
                    {
                        "role": "user",
                        "content": build_initial_user_message(
                            case_meta=desc_enriched,
                            baseline_metrics=baro_enriched,
                            budgets=self.budgets,
                            enable_call_edges=self.enable_call_edges,
                        ),
                    },
                ]
                usage.duration_s = _elapsed()
                budget_hit = baseline_deadline or _check_budget(usage, check_steps=False)
                updates = {
                    "case_meta": desc_enriched,
                    "default_window": win,
                    "candidate_services": candidates,
                    "baseline_service_ranks": baseline_ranks,
                    "working_service_ranks": working_seeds[:10],
                    "service_evidence_scores": scores,
                    "messages": messages,
                    "evidence_map": evidence_map,
                    "next_evidence_seq": seq,
                    "executed_signatures": init_sigs,
                    "usage": usage,
                }
                if budget_hit:
                    updates.update(_stop_for_budget(0, usage, budget_hit))
                return updates

            # --- 节点 2：规划下一步查询 ---
            def plan_next_step(state: InvestigationState) -> dict[str, Any]:
                usage = state["usage"].model_copy(deep=True)
                pre_hit = _check_budget(usage, check_steps=True)
                if pre_hit:
                    return _stop_for_budget(state["step"], usage, pre_hit)

                next_step = state["step"] + 1
                msgs = list(state["messages"])
                reminder = build_status_reminder(
                    usage=usage,
                    budgets=self.budgets,
                    evidence_map=state["evidence_map"],
                    working_ranks=state["working_service_ranks"],
                )
                call_messages = msgs + [{"role": "user", "content": reminder}]
                tools = openai_tool_specs(
                    include_finish=True,
                    include_call_edges=self.enable_call_edges,
                )

                remaining = CompletionBudget(
                    self.budgets.max_tokens - usage.total_tokens,
                    self.budgets.max_cost_usd - usage.cost_usd,
                    self.budgets.max_duration_s - (self.clock() - started_at),
                )
                try:
                    llm_resp = self.chat_model.complete(call_messages, tools, remaining=remaining)
                except ModelBudgetError as exc:
                    if exc.request_started:
                        usage.steps_used += 1
                        usage.unpriced_model = True
                        return {"step": next_step, **_stop_for_budget(next_step, usage, str(exc))}
                    return _stop_for_budget(state["step"], usage, str(exc))
                except ModelResponseError as exc:
                    usage.steps_used += 1
                    usage.input_tokens += exc.input_tokens
                    usage.output_tokens += exc.output_tokens
                    usage.total_tokens = usage.input_tokens + usage.output_tokens
                    if exc.cost_usd is None:
                        usage.unpriced_model = True
                    else:
                        usage.cost_usd += exc.cost_usd
                    usage.duration_s = _elapsed()
                    setattr(exc, "cumulative_usage", usage)
                    raise
                usage.steps_used += 1
                usage.input_tokens += llm_resp.input_tokens
                usage.output_tokens += llm_resp.output_tokens
                usage.total_tokens = usage.input_tokens + usage.output_tokens
                if llm_resp.cost_usd is None:
                    usage.unpriced_model = True
                else:
                    usage.cost_usd += llm_resp.cost_usd
                usage.duration_s = _elapsed()

                assistant_msg: dict[str, Any] = {"role": "assistant", "content": llm_resp.content or ""}
                if llm_resp.tool_calls:
                    assistant_msg["tool_calls"] = [
                        {
                            "id": tc.call_id,
                            "type": "function",
                            "function": {"name": tc.name, "arguments": tc.raw_arguments},
                        }
                        for tc in llm_resp.tool_calls
                    ]
                msgs.append(assistant_msg)

                _emit(
                    "step_planned",
                    next_step,
                    {
                        "thought": (llm_resp.content or "")[:500],
                        "planned_tools": [tc.name for tc in llm_resp.tool_calls],
                        "input_tokens": llm_resp.input_tokens,
                        "output_tokens": llm_resp.output_tokens,
                        "cost_usd": llm_resp.cost_usd,
                    },
                )

                # 检查 Token / 费用 / 耗时硬预算是否在本次推理后立即超限
                hard_resource_hit = _check_budget(usage, check_steps=False)
                if hard_resource_hit:
                    _emit("budget_triggered", next_step, {"reason": hard_resource_hit})
                    return {
                        "step": next_step,
                        "messages": msgs,
                        "planned_tool_calls": [],
                        "usage": usage,
                        "should_stop": True,
                        "stop_reason": "budget_exhausted",
                        "stop_detail": hard_resource_hit,
                    }

                if not llm_resp.tool_calls:
                    # 模型未发出任何工具调用，提醒使用工具或提交报告
                    msgs.append(
                        {
                            "role": "user",
                            "content": "请通过工具查询遥测证据，或调用 finish_investigation 提交结构化报告。",
                        }
                    )
                    return {
                        "step": next_step,
                        "messages": msgs,
                        "planned_tool_calls": [],
                        "usage": usage,
                        "consecutive_invalid": state["consecutive_invalid"] + 1,
                    }

                return {
                    "step": next_step,
                    "messages": msgs,
                    "planned_tool_calls": llm_resp.tool_calls,
                    "usage": usage,
                }

            # --- 节点 3：调用工具取证（含参数校验、重复拦截、越界引用拦截） ---
            def execute_tools(state: InvestigationState) -> dict[str, Any]:
                step = state["step"]
                usage = state["usage"].model_copy(deep=True)
                msgs = list(state["messages"])
                evidence_map = dict(state["evidence_map"])
                seq = state["next_evidence_seq"]
                executed_sigs = dict(state["executed_signatures"])
                coverage_notes = list(state["data_coverage_notes"])
                intercepts = list(state["citation_intercepts"])
                retry_used = state["citation_retry_used"]
                consec_dup = state["consecutive_duplicates"]
                consec_inv = state["consecutive_invalid"]
                scores = dict(state["service_evidence_scores"])

                should_stop = state["should_stop"]
                stop_reason = state["stop_reason"]
                stop_detail = state["stop_detail"]
                draft_submission = state["draft_submission"]
                any_valid_in_step = False
                any_invalid_in_step = False

                for tc in state["planned_tool_calls"]:
                    # 1) 解析 JSON 参数
                    try:
                        parsed_args = json.loads(tc.raw_arguments or "{}")
                    except Exception:
                        usage.invalid_param_count += 1
                        any_invalid_in_step = True
                        err_payload = {"error": "工具参数 JSON 解析失败"}
                        _emit(
                            "tool_validation_error",
                            step,
                            {"tool": tc.name, "reason": err_payload["error"]},
                        )
                        msgs.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.call_id,
                                "content": json.dumps(err_payload, ensure_ascii=False),
                            }
                        )
                        continue

                    # 2) Pydantic v2 强类型参数校验（消融关闭调用边工具时显式拒绝）
                    if not self.enable_call_edges and tc.name == "compare_call_edges":
                        usage.invalid_param_count += 1
                        any_invalid_in_step = True
                        err_payload = {"error": "当前消融配置已禁用 compare_call_edges 工具"}
                        _emit(
                            "tool_validation_error",
                            step,
                            {"tool": tc.name, "reason": err_payload["error"]},
                        )
                        msgs.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.call_id,
                                "content": json.dumps(err_payload, ensure_ascii=False),
                            }
                        )
                        continue
                    try:
                        norm_args = validate_tool_args(tc.name, parsed_args)
                    except ToolValidationFailure as exc:
                        usage.invalid_param_count += 1
                        any_invalid_in_step = True
                        err_payload = {"error": str(exc)}
                        _emit(
                            "tool_validation_error",
                            step,
                            {"tool": tc.name, "reason": str(exc)},
                        )
                        msgs.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.call_id,
                                "content": json.dumps(err_payload, ensure_ascii=False),
                            }
                        )
                        continue

                    # 3) 处理结束调查与引用强校验
                    if tc.name == "finish_investigation":
                        violations = validate_report_citations(
                            norm_args,
                            valid_evidence_ids=set(evidence_map.keys()),
                            candidate_services=set(state["candidate_services"]),
                            strict=False,
                        )
                        if violations:
                            usage.citation_intercept_count += len(violations)
                            intercepts.extend(violations)
                            _emit(
                                "citation_intercepted",
                                step,
                                {
                                    "violations": violations,
                                    "valid_evidence_ids": list(evidence_map.keys()),
                                },
                            )
                            can_retry = (not retry_used) and (usage.steps_used < self.budgets.max_steps)
                            if can_retry:
                                retry_used = True
                                reject_msg = {
                                    "accepted": False,
                                    "error": "提交被拦截：包含越界 evidence_id 或非法候选服务",
                                    "violations": violations,
                                    "valid_evidence_ids": list(evidence_map.keys()),
                                    "instruction": "请仅引用 valid_evidence_ids 中的真实编号重新调用 finish_investigation。",
                                }
                                msgs.append(
                                    {
                                        "role": "tool",
                                        "tool_call_id": tc.call_id,
                                        "content": json.dumps(reject_msg, ensure_ascii=False),
                                    }
                                )
                                continue
                            # 无剩余重试步数时，保存草稿交由 finalize_report 执行确定性剥离修正
                            draft_submission = norm_args
                            should_stop = True
                            stop_reason = norm_args["stop_reason"]
                            stop_detail = norm_args["stop_detail"] + "（越界引用已由引擎拦截并剥离）"
                            msgs.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": tc.call_id,
                                    "content": json.dumps({"accepted": True, "sanitized": True}, ensure_ascii=False),
                                }
                            )
                            break

                        any_valid_in_step = True
                        consec_dup = 0
                        draft_submission = norm_args
                        should_stop = True
                        stop_reason = norm_args["stop_reason"]
                        stop_detail = norm_args["stop_detail"]
                        msgs.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.call_id,
                                "content": json.dumps({"accepted": True}, ensure_ascii=False),
                            }
                        )
                        break

                    # 4) 拦截重复工具调用
                    sig = canonical_call_signature(tc.name, norm_args)
                    if sig in executed_sigs:
                        usage.duplicate_call_count += 1
                        consec_dup += 1
                        prev_eids = executed_sigs[sig]
                        dup_msg = {
                            "duplicate_call": True,
                            "message": "相同工具与参数的查询已执行过，请直接复用已有 evidence_id，勿重复调用",
                            "existing_evidence_ids": prev_eids,
                        }
                        _emit(
                            "duplicate_call_intercepted",
                            step,
                            {"tool": tc.name, "args": norm_args, "existing_evidence_ids": prev_eids},
                        )
                        msgs.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.call_id,
                                "content": json.dumps(dup_msg, ensure_ascii=False),
                            }
                        )
                        continue

                    # 5) 在隔离沙箱中执行真实只读查询
                    t0 = self.clock()
                    try:
                        raw_res = _query(tc.name, norm_args)
                    except ModelBudgetError as exc:
                        stop_detail = str(exc)
                        _emit("budget_triggered", step, {"reason": stop_detail})
                        should_stop = True
                        stop_reason = "budget_exhausted"
                        break
                    elapsed_ms = round((self.clock() - t0) * 1000, 1)
                    usage.tool_calls_count += 1

                    if "error" in raw_res:
                        usage.invalid_param_count += 1
                        any_invalid_in_step = True
                        _emit(
                            "tool_called",
                            step,
                            {
                                "tool": tc.name,
                                "args": norm_args,
                                "ok": False,
                                "error": raw_res["error"],
                                "duration_ms": elapsed_ms,
                            },
                        )
                        msgs.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.call_id,
                                "content": json.dumps(raw_res, ensure_ascii=False),
                            }
                        )
                        continue

                    any_valid_in_step = True
                    consec_dup = 0
                    enriched_res, new_evs, seq = register_tool_evidence(
                        case_id=case_id,
                        step=step,
                        tool_name=tc.name,
                        tool_result=raw_res,
                        default_window=state["default_window"],
                        next_seq=seq,
                    )
                    new_eids = [ev.evidence_id for ev in new_evs]
                    executed_sigs[sig] = new_eids
                    for ev in new_evs:
                        evidence_map[ev.evidence_id] = ev
                        if ev.service and ev.service in state["candidate_services"]:
                            scores[ev.service] = round(scores.get(ev.service, 5.0) + 3.0, 2)
                    if new_evs and self.evidence_sink is not None:
                        self.evidence_sink(new_evs)

                    for note in enriched_res.get("missing_evidence_notes") or []:
                        if note not in coverage_notes:
                            coverage_notes.append(note)

                    _emit(
                        "tool_called",
                        step,
                        {
                            "tool": tc.name,
                            "args": norm_args,
                            "ok": True,
                            "duration_ms": elapsed_ms,
                            "new_evidence_ids": new_eids,
                            "truncated": bool(enriched_res.get("truncated")),
                        },
                    )
                    if new_evs:
                        _emit(
                            "evidence_registered",
                            step,
                            {
                                "items": [
                                    {
                                        "evidence_id": ev.evidence_id,
                                        "service": ev.service,
                                        "tool_name": ev.tool_name,
                                        "summary": ev.summary,
                                    }
                                    for ev in new_evs
                                ]
                            },
                        )
                    msgs.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.call_id,
                            "content": json.dumps(enriched_res, ensure_ascii=False),
                        }
                    )

                if any_valid_in_step:
                    consec_inv = 0
                elif any_invalid_in_step:
                    consec_inv += 1

                usage.duration_s = _elapsed()
                return {
                    "messages": msgs,
                    "planned_tool_calls": [],
                    "evidence_map": evidence_map,
                    "next_evidence_seq": seq,
                    "executed_signatures": executed_sigs,
                    "data_coverage_notes": coverage_notes,
                    "citation_intercepts": intercepts,
                    "citation_retry_used": retry_used,
                    "consecutive_duplicates": consec_dup,
                    "consecutive_invalid": consec_inv,
                    "service_evidence_scores": scores,
                    "usage": usage,
                    "should_stop": should_stop,
                    "stop_reason": stop_reason,
                    "stop_detail": stop_detail,
                    "draft_submission": draft_submission,
                }

            # --- 节点 4：更新候选排名与停止条件判定 ---
            def update_hypotheses(state: InvestigationState) -> dict[str, Any]:
                step = state["step"]
                usage = state["usage"].model_copy(deep=True)
                scores = state["service_evidence_scores"]
                prev_working = state["working_service_ranks"]

                if state["draft_submission"] is not None:
                    draft_svcs = [
                        item["service"]
                        for item in state["draft_submission"].get("service_rankings", [])
                        if item.get("service") in state["candidate_services"]
                    ]
                    new_working = list(dict.fromkeys(draft_svcs + prev_working))[:10]
                else:
                    ranked_by_score = sorted(
                        scores.keys(),
                        key=lambda s: (scores[s], -state["baseline_service_ranks"].index(s) if s in state["baseline_service_ranks"] else -999),
                        reverse=True,
                    )
                    new_working = ranked_by_score[:10]

                if new_working != prev_working:
                    _emit(
                        "ranking_updated",
                        step,
                        {"previous_top5": prev_working[:5], "current_top5": new_working[:5]},
                    )

                if state["should_stop"]:
                    return {"working_service_ranks": new_working, "usage": usage}

                # 连续重复或无效调用熔断保护
                if state["consecutive_duplicates"] >= 2:
                    return {
                        "working_service_ranks": new_working,
                        "usage": usage,
                        "should_stop": True,
                        "stop_reason": "insufficient_evidence",
                        "stop_detail": "连续重复调用相同工具与参数触发防死循环停手，现有证据不足以进一步推进",
                    }
                if state["consecutive_invalid"] >= 3:
                    return {
                        "working_service_ranks": new_working,
                        "usage": usage,
                        "should_stop": True,
                        "stop_reason": "insufficient_evidence",
                        "stop_detail": "连续多次无效工具调用触发保护停手，现有证据不足以进一步确认",
                    }

                post_hit = _check_budget(usage, check_steps=True)
                if post_hit:
                    _emit("budget_triggered", step, {"reason": post_hit})
                    return {
                        "working_service_ranks": new_working,
                        "usage": usage,
                        "should_stop": True,
                        "stop_reason": "budget_exhausted",
                        "stop_detail": post_hit,
                    }

                return {"working_service_ranks": new_working, "usage": usage}

            # --- 节点 5：收敛并生成强校验报告 ---
            def finalize_report(state: InvestigationState) -> dict[str, Any]:
                usage = state["usage"].model_copy(deep=True)
                usage.duration_s = _elapsed()
                reason: StopReason = state["stop_reason"] or "budget_exhausted"
                detail = state["stop_detail"] or "达到调查终止条件"

                report = build_validated_final_report(
                    run_id=run_id,
                    case_id=case_id,
                    stop_reason=reason,
                    stop_detail=detail,
                    baseline_service_ranks=state["baseline_service_ranks"],
                    working_service_ranks=state["working_service_ranks"],
                    candidate_services=state["candidate_services"],
                    evidence_map=state["evidence_map"],
                    draft=state["draft_submission"],
                    prior_intercepts=state["citation_intercepts"],
                    data_coverage_notes=state["data_coverage_notes"],
                )
                _emit(
                    "run_completed",
                    state["step"],
                    {
                        "stop_reason": report.stop_reason,
                        "stop_detail": report.stop_detail,
                        "top_services": report.final_service_ranks[:5],
                        "usage": usage.model_dump(),
                    },
                )
                return {"final_report": report, "usage": usage}

            # --- 组装 LangGraph 状态图与条件边 ---
            graph = StateGraph(InvestigationState)
            graph.add_node("init_baseline", init_baseline)
            graph.add_node("plan_next_step", plan_next_step)
            graph.add_node("execute_tools", execute_tools)
            graph.add_node("update_hypotheses", update_hypotheses)
            graph.add_node("finalize_report", finalize_report)

            graph.add_edge(START, "init_baseline")
            graph.add_conditional_edges(
                "init_baseline",
                lambda st: "finalize_report" if st["should_stop"] else "plan_next_step",
                {"plan_next_step": "plan_next_step", "finalize_report": "finalize_report"},
            )
            graph.add_conditional_edges(
                "plan_next_step",
                lambda st: "finalize_report" if st["should_stop"] else (
                    "execute_tools" if st["planned_tool_calls"] else "update_hypotheses"
                ),
                {
                    "execute_tools": "execute_tools",
                    "update_hypotheses": "update_hypotheses",
                    "finalize_report": "finalize_report",
                },
            )
            graph.add_edge("execute_tools", "update_hypotheses")
            graph.add_conditional_edges(
                "update_hypotheses",
                lambda st: "finalize_report" if st["should_stop"] else "plan_next_step",
                {"plan_next_step": "plan_next_step", "finalize_report": "finalize_report"},
            )
            graph.add_edge("finalize_report", END)

            compiled = graph.compile()
            initial_state: InvestigationState = {
                "run_id": run_id,
                "case_id": case_id,
                "step": 0,
                "case_meta": {},
                "default_window": TimeWindow(start=0, end=1, inject_time=0),
                "candidate_services": [],
                "baseline_service_ranks": [],
                "working_service_ranks": [],
                "service_evidence_scores": {},
                "messages": [],
                "planned_tool_calls": [],
                "evidence_map": {},
                "next_evidence_seq": 1,
                "executed_signatures": {},
                "data_coverage_notes": [],
                "citation_intercepts": [],
                "citation_retry_used": False,
                "consecutive_duplicates": 0,
                "consecutive_invalid": 0,
                "usage": RunUsage(),
                "should_stop": False,
                "stop_reason": None,
                "stop_detail": "",
                "draft_submission": None,
                "final_report": None,
            }
            # 设置充裕的图递归步数，实际调查轮数由 BudgetLimits 硬预算精确接管
            recursion_cap = max(50, self.budgets.max_steps * 6 + 20)
            final_state = compiled.invoke(initial_state, config={"recursion_limit": recursion_cap})
            assert final_state["final_report"] is not None
            return (
                final_state["final_report"],
                events,
                final_state["evidence_map"],
                final_state["usage"],
            )
