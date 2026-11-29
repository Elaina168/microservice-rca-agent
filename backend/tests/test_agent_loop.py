"""LangGraph 调查状态机离线回归测试：正常结束、证据不足、四维硬预算、引用越界拦截、重复调用与无效参数。"""
from __future__ import annotations

import json
import re
from typing import Any

import pytest

from app.agent.graph import InvestigationRunner
from app.agent.llm import LLMResponse, LLMToolCall
from app.agent.validator import CitationViolationError, validate_report_citations
from app.cli import collect_report_evidence_ids
from app.models import BudgetLimits
from tests.conftest import ScriptedChatModel


def _extract_eids(messages: list[dict[str, Any]]) -> list[str]:
    """从上下文消息中提取全部已真实出现的 ev_xxxx 证据编号。"""
    text = json.dumps(messages, ensure_ascii=False)
    return list(dict.fromkeys(re.findall(r"\bev_\d{4}\b", text)))


def test_normal_completion_corrects_baro_ranking_with_verified_evidence(synthetic_blind_env):
    dev_case = synthetic_blind_env["dev_case"]

    def step1(_msgs: list[dict[str, Any]], _step: int) -> LLMResponse:
        return LLMResponse(
            content="先检查跨服务调用边与下游 ts-route-service 指标和日志。",
            tool_calls=[
                LLMToolCall("tc_1", "compare_call_edges", "{}"),
                LLMToolCall("tc_2", "get_metric", json.dumps({"name": "ts-route-service_cpu"})),
                LLMToolCall("tc_3", "search_logs", json.dumps({"service": "ts-route-service", "pattern": "saturated"})),
            ],
            input_tokens=400,
            output_tokens=120,
            cost_usd=0.002,
        )

    def step2(msgs: list[dict[str, Any]], _step: int) -> LLMResponse:
        eids = _extract_eids(msgs)
        assert len(eids) >= 4
        submission = {
            "stop_reason": "completed",
            "stop_detail": "调用边、CPU 指标与线程池饱和日志一致指向下游 ts-route-service。",
            "service_rankings": [
                {
                    "service": "ts-route-service",
                    "fault_type": "cpu",
                    "confidence": "high",
                    "rationale": "注入后 getRouteById 子调用延迟飙升且 CPU 升至 92%，伴随线程池饱和日志。",
                    "evidence_ids": [eids[-2], eids[-1]],
                },
                {
                    "service": "ts-travel-service",
                    "fault_type": "unknown",
                    "confidence": "low",
                    "rationale": "主要受下游 ts-route-service 慢调用拖累。",
                    "evidence_ids": [eids[-3]],
                },
            ],
            "observations": [
                {
                    "polarity": "supporting",
                    "service": "ts-route-service",
                    "statement": "ts-travel-service -> ts-route-service 调用边延迟与 CPU 同步跃升。",
                    "evidence_ids": [eids[-3], eids[-2]],
                },
                {
                    "polarity": "refuting",
                    "service": "ts-admin-travel-service",
                    "statement": "上游延迟波动由下游调用链传导引起，非自身资源瓶颈。",
                    "evidence_ids": [eids[1], eids[-3]],
                },
            ],
            "unverified_mechanisms": [
                {
                    "service": "ts-ui-dashboard",
                    "mechanism": "前端入口请求与后端慢调用链的单请求级映射",
                    "missing_evidence": "traces.csv 不含 ts-ui-dashboard Span 且 statusCode 全空。",
                    "evidence_ids": [eids[-3]],
                }
            ],
        }
        return LLMResponse(
            content="证据闭环，提交最终报告。",
            tool_calls=[LLMToolCall("tc_finish", "finish_investigation", json.dumps(submission, ensure_ascii=False))],
            input_tokens=500,
            output_tokens=180,
            cost_usd=0.003,
        )

    model = ScriptedChatModel([step1, step2])
    runner = InvestigationRunner(
        chat_model=model,
        budgets=BudgetLimits(max_steps=6, max_tokens=10000, max_cost_usd=0.10, max_duration_s=60.0),
    )
    report, events, evidence_map, usage = runner.run(run_id="run_normal_01", case_dir=dev_case)

    assert report.stop_reason == "completed"
    # BARO 首项不是 ts-route-service，调查后成功将 ts-route-service 提升至第 1 名
    assert report.baseline_service_ranks[0] == "ts-admin-travel-service"
    assert report.final_service_ranks[0] == "ts-route-service"
    top_change = next(c for c in report.rank_changes if c.service == "ts-route-service")
    assert top_change.final_rank == 1
    assert top_change.direction == "up"
    assert usage.steps_used == 2
    assert usage.citation_intercept_count == 0
    assert any(e.event_type == "run_completed" for e in events)
    assert set(_extract_eids([report.model_dump()])) <= set(evidence_map.keys())


def test_insufficient_evidence_stop_keeps_fault_unknown(synthetic_blind_env):
    dev_case = synthetic_blind_env["dev_case"]

    def step1(msgs: list[dict[str, Any]], _step: int) -> LLMResponse:
        eids = _extract_eids(msgs)
        submission = {
            "stop_reason": "insufficient_evidence",
            "stop_detail": "仅观测到多服务延迟上升，缺少能区分网络延迟与丢包重试的请求状态证据。",
            "service_rankings": [
                {
                    "service": "ts-admin-travel-service",
                    "fault_type": "unknown",
                    "confidence": "low",
                    "rationale": "基线指标波动最大，但故障机制无法单凭现有指标确认。",
                    "evidence_ids": [eids[1]],
                }
            ],
            "observations": [
                {
                    "polarity": "neutral",
                    "service": "ts-admin-travel-service",
                    "statement": "注入后 P95 延迟上升，但尚无底层错误码佐证。",
                    "evidence_ids": [eids[1]],
                }
            ],
            "unverified_mechanisms": [
                {
                    "service": "ts-admin-travel-service",
                    "mechanism": "延迟上升究竟源于自身阻塞还是下游网络异常",
                    "missing_evidence": "尚未获得非空 statusCode 或明确异常堆栈。",
                    "evidence_ids": [eids[0]],
                }
            ],
        }
        return LLMResponse(
            content="证据不足，主动停手。",
            tool_calls=[LLMToolCall("tc_stop", "finish_investigation", json.dumps(submission, ensure_ascii=False))],
            input_tokens=200,
            output_tokens=100,
            cost_usd=0.001,
        )

    runner = InvestigationRunner(
        chat_model=ScriptedChatModel([step1]),
        budgets=BudgetLimits(max_steps=5, max_tokens=8000, max_cost_usd=0.10, max_duration_s=60.0),
    )
    report, _, _, _ = runner.run(run_id="run_insuff_01", case_dir=dev_case)
    assert report.stop_reason == "insufficient_evidence"
    assert report.service_rankings[0].fault_type == "unknown"
    assert len(report.unverified_mechanisms) == 1


@pytest.mark.parametrize(
    "budget_kwargs,resp_kwargs,expected_keyword",
    [
        ({"max_steps": 1, "max_tokens": 10000, "max_cost_usd": 1.0, "max_duration_s": 60.0}, {"input_tokens": 100, "output_tokens": 50, "cost_usd": 0.001}, "步数硬预算"),
        ({"max_steps": 5, "max_tokens": 300, "max_cost_usd": 1.0, "max_duration_s": 60.0}, {"input_tokens": 250, "output_tokens": 100, "cost_usd": 0.001}, "Token 硬预算"),
        ({"max_steps": 5, "max_tokens": 10000, "max_cost_usd": 0.005, "max_duration_s": 60.0}, {"input_tokens": 100, "output_tokens": 50, "cost_usd": 0.008}, "费用硬预算"),
    ],
)
def test_hard_budgets_steps_tokens_and_cost_stop_deterministically(
    synthetic_blind_env, budget_kwargs, resp_kwargs, expected_keyword
):
    dev_case = synthetic_blind_env["dev_case"]
    step = LLMResponse(
        content="继续查询调用边",
        tool_calls=[LLMToolCall("tc_edge", "compare_call_edges", "{}")],
        **resp_kwargs,
    )
    runner = InvestigationRunner(
        chat_model=ScriptedChatModel([step, step, step]),
        budgets=BudgetLimits(**budget_kwargs),
    )
    report, events, evidence_map, _ = runner.run(run_id="run_budget_01", case_dir=dev_case)
    assert report.stop_reason == "budget_exhausted"
    assert expected_keyword in report.stop_detail
    assert any(e.event_type == "budget_triggered" for e in events)
    assert set(_extract_eids([report.model_dump()])) <= set(evidence_map.keys())


def test_hard_duration_budget_stops_deterministically(synthetic_blind_env):
    dev_case = synthetic_blind_env["dev_case"]
    ticks = iter([0.0, 0.2, 0.5, 2.5, 3.0, 3.5, 4.0])

    def fake_clock() -> float:
        return next(ticks, 5.0)

    runner = InvestigationRunner(
        chat_model=ScriptedChatModel([]),
        budgets=BudgetLimits(max_steps=5, max_tokens=10000, max_cost_usd=1.0, max_duration_s=1.0),
        clock=fake_clock,
    )
    report, events, _, _ = runner.run(run_id="run_timeout_01", case_dir=dev_case)
    assert report.stop_reason == "budget_exhausted"
    assert "耗时硬预算" in report.stop_detail
    assert any(e.event_type == "budget_triggered" for e in events)


def test_out_of_bounds_citation_strict_validator_and_graph_interception(synthetic_blind_env):
    # 1) 直接验证严格校验器对越界 evidence_id 与非法服务的报错拦截
    bad_draft = {
        "service_rankings": [
            {
                "service": "ts-nonexistent-service",
                "fault_type": "cpu",
                "confidence": "high",
                "rationale": "伪造服务",
                "evidence_ids": ["ev_9999"],
            }
        ],
        "observations": [
            {
                "polarity": "supporting",
                "service": "ts-route-service",
                "statement": "伪造引用",
                "evidence_ids": ["ev_8888"],
            }
        ],
        "unverified_mechanisms": [],
    }
    with pytest.raises(CitationViolationError) as exc_info:
        validate_report_citations(
            bad_draft,
            valid_evidence_ids={"ev_0001", "ev_0002"},
            candidate_services={"ts-route-service"},
            strict=True,
        )
    assert "ev_9999" in str(exc_info.value)
    assert "ev_8888" in str(exc_info.value)

    # 2) 验证状态机拦截越界引用、打回重试并确保最终落盘报告 100% 无越界编号
    dev_case = synthetic_blind_env["dev_case"]

    def step1_bad_cite(msgs: list[dict[str, Any]], _step: int) -> LLMResponse:
        eids = _extract_eids(msgs)
        bad_sub = {
            "stop_reason": "completed",
            "stop_detail": "首次提交混入幻觉编号 ev_9999",
            "service_rankings": [
                {
                    "service": "ts-route-service",
                    "fault_type": "cpu",
                    "confidence": "medium",
                    "rationale": "混入越界引用",
                    "evidence_ids": [eids[1], "ev_9999"],
                }
            ],
            "observations": [
                {
                    "polarity": "supporting",
                    "service": "ts-route-service",
                    "statement": "混入越界引用",
                    "evidence_ids": ["ev_9999"],
                }
            ],
            "unverified_mechanisms": [],
        }
        return LLMResponse(
            content="尝试提交带越界引用的报告",
            tool_calls=[LLMToolCall("tc_bad_fin", "finish_investigation", json.dumps(bad_sub, ensure_ascii=False))],
            input_tokens=150,
            output_tokens=90,
            cost_usd=0.001,
        )

    def step2_repaired(msgs: list[dict[str, Any]], _step: int) -> LLMResponse:
        # 确认上一轮工具返回了拦截错误（末尾为本轮状态提示，倒数第二条为工具拒绝响应）
        assert "提交被拦截" in json.dumps(msgs[-2:], ensure_ascii=False)
        eids = [e for e in _extract_eids(msgs) if e != "ev_9999"]
        good_sub = {
            "stop_reason": "completed",
            "stop_detail": "修正后仅引用真实已登记的证据编号",
            "service_rankings": [
                {
                    "service": "ts-route-service",
                    "fault_type": "unknown",
                    "confidence": "medium",
                    "rationale": "仅引用真实证据",
                    "evidence_ids": [eids[1]],
                }
            ],
            "observations": [
                {
                    "polarity": "supporting",
                    "service": "ts-route-service",
                    "statement": "修正后的真实指标观测",
                    "evidence_ids": [eids[1]],
                }
            ],
            "unverified_mechanisms": [],
        }
        return LLMResponse(
            content="已移除越界编号并重新提交",
            tool_calls=[LLMToolCall("tc_good_fin", "finish_investigation", json.dumps(good_sub, ensure_ascii=False))],
            input_tokens=160,
            output_tokens=90,
            cost_usd=0.001,
        )

    runner = InvestigationRunner(
        chat_model=ScriptedChatModel([step1_bad_cite, step2_repaired]),
        budgets=BudgetLimits(max_steps=4, max_tokens=10000, max_cost_usd=0.5, max_duration_s=60.0),
    )
    report, events, evidence_map, usage = runner.run(run_id="run_cite_guard_01", case_dir=dev_case)
    assert usage.citation_intercept_count >= 2
    assert any(e.event_type == "citation_intercepted" for e in events)
    assert any("ev_9999" in item for item in report.citation_intercepts)
    cited_eids = collect_report_evidence_ids(report.model_dump())
    assert "ev_9999" not in cited_eids
    assert set(cited_eids) <= set(evidence_map.keys())


def test_duplicate_calls_and_invalid_parameters_tracked_and_guarded(synthetic_blind_env):
    dev_case = synthetic_blind_env["dev_case"]

    # 第 1 步包含 4 种典型无效参数调用：坏 JSON、未知工具、时间窗颠倒、不存在的指标名
    step1_invalid = LLMResponse(
        content="测试无效参数统计",
        tool_calls=[
            LLMToolCall("inv_1", "get_metric", "{bad json"),
            LLMToolCall("inv_2", "nonexistent_tool", "{}"),
            LLMToolCall("inv_3", "trace_summary", json.dumps({"start": 1050, "end": 1010})),
            LLMToolCall("inv_4", "get_metric", json.dumps({"name": "ts-route-service_nonexistent"})),
        ],
        input_tokens=100,
        output_tokens=60,
        cost_usd=0.001,
    )
    # 第 2 步执行一次合法调用，紧接着连续 2 次完全相同的重复调用触发防死循环停手
    step2_valid_and_dups = LLMResponse(
        content="测试重复调用拦截",
        tool_calls=[
            LLMToolCall("dup_0", "compare_call_edges", json.dumps({"top_k": 20})),
            LLMToolCall("dup_1", "compare_call_edges", "{}"),
            LLMToolCall("dup_2", "compare_call_edges", json.dumps({"top_k": 20})),
        ],
        input_tokens=120,
        output_tokens=60,
        cost_usd=0.001,
    )

    runner = InvestigationRunner(
        chat_model=ScriptedChatModel([step1_invalid, step2_valid_and_dups]),
        budgets=BudgetLimits(max_steps=6, max_tokens=10000, max_cost_usd=0.5, max_duration_s=60.0),
    )
    report, events, _, usage = runner.run(run_id="run_dup_inv_01", case_dir=dev_case)
    assert usage.invalid_param_count == 4
    assert usage.duplicate_call_count == 2
    assert report.stop_reason == "insufficient_evidence"
    assert "重复调用" in report.stop_detail
    assert sum(1 for e in events if e.event_type == "duplicate_call_intercepted") == 2
    assert sum(1 for e in events if e.event_type == "tool_validation_error") == 3


def test_ablation_disable_call_edges_hides_and_blocks_tool(synthetic_blind_env):
    from app.tools.schemas import openai_tool_specs

    tool_names = [s["function"]["name"] for s in openai_tool_specs(include_finish=True, include_call_edges=False)]
    assert "compare_call_edges" not in tool_names

    dev_case = synthetic_blind_env["dev_case"]
    step1 = LLMResponse(
        content="尝试调用被消融禁用的工具",
        tool_calls=[LLMToolCall("c_dis", "compare_call_edges", "{}")],
        input_tokens=100,
        output_tokens=50,
        cost_usd=0.001,
    )
    runner = InvestigationRunner(
        chat_model=ScriptedChatModel([step1]),
        budgets=BudgetLimits(max_steps=1, max_tokens=10000, max_cost_usd=0.5, max_duration_s=60.0),
        enable_call_edges=False,
    )
    report, events, _, usage = runner.run(run_id="run_ablation_off", case_dir=dev_case)
    assert usage.invalid_param_count == 1
    assert any(e.event_type == "tool_validation_error" and e.payload.get("tool") == "compare_call_edges" for e in events)
    assert report.stop_reason == "budget_exhausted"
