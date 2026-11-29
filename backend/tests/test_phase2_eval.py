"""Phase 2 评测脚本统一预算、失败保留、隔离超时、严格引用回查与缓存指纹测试。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from app.agent.llm import CompletionBudget, LLMResponse, LLMToolCall, ModelBudgetError
from app.config import AppConfig
from app.models import BudgetLimits, EvidenceItem, SourceLocator, TimeWindow
from eval import run_phase2


class _FakeModel:
    def __init__(self, responses: list[LLMResponse], model_name: str = "mock/phase2") -> None:
        self.model_name = model_name
        self._responses = list(responses)
        self.calls: list[CompletionBudget] = []

    def complete(self, messages, tools, *, remaining: CompletionBudget, **kwargs) -> LLMResponse:
        self.calls.append(remaining)
        idx = len(self.calls) - 1
        return self._responses[idx]


def test_oneshot_enforces_token_budget_and_preserves_usage_on_parse_error(synthetic_blind_env, tmp_path):
    cfg = AppConfig(
        blind_root=synthetic_blind_env["blind_root"],
        split_file=synthetic_blind_env["split_file"],
        runs_dir=synthetic_blind_env["runs_dir"],
    )
    case_dir = synthetic_blind_env["dev_case"]

    # 1) 100 Token 硬预算下收到 310 Token 响应：必须拒收（ranks=[]）并保留实际消耗
    over_model = _FakeModel([
        LLMResponse(
            content='{"ranks": ["ts-route-service"], "reasoning": "ok"}',
            input_tokens=200,
            output_tokens=110,
            cost_usd=0.002,
        )
    ])
    over_pred = run_phase2._run_oneshot_case(
        case_dir,
        cfg,
        BudgetLimits(max_steps=1, max_tokens=100, max_cost_usd=0.5, max_duration_s=60.0),
        tmp_path / "traj1",
        chat_model=over_model,
    )
    assert over_pred["stop_reason"] == "budget_exhausted"
    assert over_pred["ranks"] == []
    assert over_pred["usage"]["total_tokens"] == 310
    assert over_pred["usage"]["cost_usd"] == 0.002

    # 2) 模型已计费返回但 JSON 解析失败：不得把 Token 和费用归零
    bad_json_model = _FakeModel([
        LLMResponse(content="not valid json at all", input_tokens=180, output_tokens=45, cost_usd=0.0015)
    ])
    err_pred = run_phase2._run_oneshot_case(
        case_dir,
        cfg,
        BudgetLimits(max_steps=1, max_tokens=5000, max_cost_usd=0.5, max_duration_s=60.0),
        tmp_path / "traj2",
        chat_model=bad_json_model,
    )
    assert err_pred["stop_reason"] == "error"
    assert err_pred["ranks"] == []
    assert err_pred["usage"]["steps"] == 1
    assert err_pred["usage"]["input_tokens"] == 180
    assert err_pred["usage"]["output_tokens"] == 45
    assert err_pred["usage"]["total_tokens"] == 225
    assert err_pred["usage"]["cost_usd"] == 0.0015


def test_official_react_stops_immediately_at_cost_limit_and_enforces_sandbox_timeout(
    synthetic_blind_env, tmp_path, monkeypatch
):
    cfg = AppConfig(
        blind_root=synthetic_blind_env["blind_root"],
        split_file=synthetic_blind_env["split_file"],
        runs_dir=synthetic_blind_env["runs_dir"],
    )
    case_dir = synthetic_blind_env["dev_case"]

    # 1) 第 1 步即触达费用上限 $0.01，绝不再发出额外的强制 submit 调用
    model = _FakeModel([
        LLMResponse(
            content="step 1",
            tool_calls=[LLMToolCall("c1", "describe_case", "{}")],
            input_tokens=300,
            output_tokens=80,
            cost_usd=0.01,
        ),
        LLMResponse(
            content="must not be called",
            tool_calls=[LLMToolCall("c2", "submit", '{"ranks": ["ts-route-service"]}')],
            input_tokens=100,
            output_tokens=50,
            cost_usd=0.005,
        ),
    ])
    pred = run_phase2._run_official_react_case(
        case_dir,
        cfg,
        BudgetLimits(max_steps=5, max_tokens=50000, max_cost_usd=0.01, max_duration_s=60.0),
        tmp_path / "traj_cost",
        chat_model=model,
    )
    assert len(model.calls) == 1
    assert pred["stop_reason"] == "budget_exhausted"
    assert pred["ranks"] == []
    assert pred["usage"]["steps"] == 1
    assert pred["usage"]["tool_calls"] == 1
    assert pred["usage"]["cost_usd"] == 0.01

    # 2) 官方沙箱进程卡死时按剩余耗时预算强制终止，不挂起评测进程
    monkeypatch.setattr(
        "eval.run_phase2.build_sandbox_command",
        lambda *args, **kwargs: [sys.executable, "-c", "import sys,time; sys.stdin.readline(); time.sleep(30)"],
    )
    with run_phase2.OfficialSandboxSession(case_dir, timeout_s=0.1) as session:
        with pytest.raises(TimeoutError):
            session.call_tool("describe_case", {}, timeout_s=0.1)
        assert session._proc is None


def test_baro_failure_does_not_abort_batch_and_records_miss(synthetic_blind_env, tmp_path, monkeypatch):
    cfg = AppConfig(
        blind_root=synthetic_blind_env["blind_root"],
        split_file=synthetic_blind_env["split_file"],
        runs_dir=synthetic_blind_env["runs_dir"],
    )
    case_dir = synthetic_blind_env["dev_case"]

    monkeypatch.setattr(
        "app.tools.sandbox.build_sandbox_command",
        lambda *args, **kwargs: [sys.executable, "-c", "import sys,time; sys.stdin.readline(); time.sleep(30)"],
    )
    pred = run_phase2._run_baro_case(
        case_dir,
        cfg,
        BudgetLimits(max_steps=1, max_tokens=1000, max_cost_usd=0.1, max_duration_s=0.1),
    )
    assert pred["stop_reason"] == "budget_exhausted"
    assert pred["ranks"] == []
    assert pred["error"]


def test_strict_verify_evidence_lookup_rejects_partial_lines_and_mismatched_trace_or_span():
    ev = EvidenceItem(
        evidence_id="ev_0010",
        case_id="re2-tt-9001",
        step=1,
        tool_name="compare_call_edges",
        service="ts-route-service",
        time_window=TimeWindow(start=100, end=200, inject_time=150),
        locator=SourceLocator(
            file="traces.csv",
            modality="call_edges",
            csv_lines=[10, 11],
            trace_id="trace_abc",
            span_ids=["span_p", "span_c"],
            caller="ts-travel-service",
            callee="ts-route-service",
        ),
        summary="调用边",
    )

    # 要求两行但仅返回一行，且 traceID/spanID 均不匹配 -> 必须失败
    bad_partial = {
        "raw_file": "traces.csv",
        "records": [{"csv_line": 10, "traceID": "wrong_trace", "spanID": "wrong_span", "serviceName": "ts-other"}],
    }
    ok, reason = run_phase2.verify_evidence_lookup("re2-tt-9001", ev, bad_partial)
    assert ok is False and "行号" in (reason or "")

    # 行号齐全但 traceID 不匹配 -> 必须失败
    bad_trace = {
        "raw_file": "traces.csv",
        "records": [
            {"csv_line": 10, "traceID": "wrong_trace", "spanID": "span_p", "parentSpanID": "", "serviceName": "ts-travel-service", "startTimeMillis": "150000"},
            {"csv_line": 11, "traceID": "wrong_trace", "spanID": "span_c", "parentSpanID": "span_p", "serviceName": "ts-route-service", "startTimeMillis": "151000"},
        ],
    }
    ok, reason = run_phase2.verify_evidence_lookup("re2-tt-9001", ev, bad_trace)
    assert ok is False and "traceID" in (reason or "")

    # 行号与 traceID 齐全但 spanID 不匹配 -> 必须失败
    bad_span = {
        "raw_file": "traces.csv",
        "records": [
            {"csv_line": 10, "traceID": "trace_abc", "spanID": "span_p", "parentSpanID": "", "serviceName": "ts-travel-service", "startTimeMillis": "150000"},
            {"csv_line": 11, "traceID": "trace_abc", "spanID": "wrong_span", "parentSpanID": "span_p", "serviceName": "ts-route-service", "startTimeMillis": "151000"},
        ],
    }
    ok, reason = run_phase2.verify_evidence_lookup("re2-tt-9001", ev, bad_span)
    assert ok is False and "spanID" in (reason or "")

    # 行号和 ID 均正确，但父子 Span 未相连 -> 必须失败
    bad_unlinked = {
        "raw_file": "traces.csv",
        "records": [
            {"csv_line": 10, "traceID": "trace_abc", "spanID": "span_p", "parentSpanID": "", "serviceName": "ts-travel-service", "startTimeMillis": "150000"},
            {"csv_line": 11, "traceID": "trace_abc", "spanID": "span_c", "parentSpanID": "other_parent", "serviceName": "ts-route-service", "startTimeMillis": "151000"},
        ],
    }
    ok, reason = run_phase2.verify_evidence_lookup("re2-tt-9001", ev, bad_unlinked)
    assert ok is False and "父子" in (reason or "")

    # 行号、ID 和父子链接正确，但调用方向反了 -> 必须失败
    bad_direction = {
        "raw_file": "traces.csv",
        "records": [
            {"csv_line": 10, "traceID": "trace_abc", "spanID": "span_p", "parentSpanID": "", "serviceName": "ts-route-service", "startTimeMillis": "150000"},
            {"csv_line": 11, "traceID": "trace_abc", "spanID": "span_c", "parentSpanID": "span_p", "serviceName": "ts-travel-service", "startTimeMillis": "151000"},
        ],
    }
    ok, reason = run_phase2.verify_evidence_lookup("re2-tt-9001", ev, bad_direction)
    assert ok is False and "方向" in (reason or "")

    # 行号、ID、父子链接与方向均正确，但时间越界 -> 必须失败
    bad_time = {
        "raw_file": "traces.csv",
        "records": [
            {"csv_line": 10, "traceID": "trace_abc", "spanID": "span_p", "parentSpanID": "", "serviceName": "ts-travel-service", "startTimeMillis": "50000"},
            {"csv_line": 11, "traceID": "trace_abc", "spanID": "span_c", "parentSpanID": "span_p", "serviceName": "ts-route-service", "startTimeMillis": "151000"},
        ],
    }
    ok, reason = run_phase2.verify_evidence_lookup("re2-tt-9001", ev, bad_time)
    assert ok is False and "时间戳越界" in (reason or "")

    # 全部严格匹配 -> 通过
    good = {
        "raw_file": "traces.csv",
        "records": [
            {"csv_line": 10, "traceID": "trace_abc", "spanID": "span_p", "parentSpanID": "", "serviceName": "ts-travel-service", "startTimeMillis": "150000"},
            {"csv_line": 11, "traceID": "trace_abc", "spanID": "span_c", "parentSpanID": "span_p", "serviceName": "ts-route-service", "startTimeMillis": "151000"},
        ],
    }
    ok, reason = run_phase2.verify_evidence_lookup("re2-tt-9001", ev, good)
    assert ok is True and reason is None


def test_resume_cache_invalidates_when_budgets_change(synthetic_blind_env, tmp_path, monkeypatch):
    cfg = AppConfig(
        blind_root=synthetic_blind_env["blind_root"],
        split_file=synthetic_blind_env["split_file"],
        runs_dir=synthetic_blind_env["runs_dir"],
    )
    monkeypatch.setattr("eval.run_phase2.AppConfig.from_env", lambda: cfg)
    out_dir = tmp_path / "eval_out"
    out_dir.mkdir()

    # 写入一个旧配置指纹的缓存条目
    old_fp = run_phase2.compute_config_fingerprint(
        method="baro",
        model_name=cfg.llm_model,
        budgets=BudgetLimits(max_steps=5, max_tokens=10000, max_cost_usd=0.1, max_duration_s=60.0),
        tool_max_chars=cfg.tool_max_chars,
    )
    (out_dir / "baro.jsonl").write_text(
        json.dumps({"case_id": "re2-tt-9001", "ranks": ["stale-service"], "config_fingerprint": old_fp}) + "\n",
        encoding="utf-8",
    )

    called = []

    def fake_baro(case_dir, _cfg, _budgets):
        called.append(case_dir.name)
        return {"case_id": case_dir.name, "ranks": ["ts-route-service"], "stop_reason": "completed", "usage": {}}

    monkeypatch.setattr("eval.run_phase2._run_baro_case", fake_baro)

    # 预算修改后再次运行：不应复用旧缓存，必须重跑并刷新指纹
    ns = argparse.Namespace(
        split="dev",
        methods=["baro"],
        cases=["re2-tt-9001"],
        out_dir=str(out_dir),
        max_steps=10,
        max_tokens=200000,
        max_cost_usd=0.25,
        max_duration_s=180.0,
        force=False,
    )
    assert run_phase2.cmd_run(ns) == 0
    assert called == ["re2-tt-9001"]

    # 相同预算再次续跑：命中新指纹缓存，不再重跑
    assert run_phase2.cmd_run(ns) == 0
    assert called == ["re2-tt-9001"]


def test_evaluate_forces_utf8_for_chinese_predictions(synthetic_blind_env, tmp_path, monkeypatch):
    cfg = AppConfig(
        blind_root=synthetic_blind_env["blind_root"],
        split_file=synthetic_blind_env["split_file"],
        runs_dir=synthetic_blind_env["runs_dir"],
    )
    monkeypatch.setattr("eval.run_phase2.AppConfig.from_env", lambda: cfg)
    out_dir = tmp_path / "eval_utf8"
    out_dir.mkdir()
    answers = tmp_path / "answers.jsonl"
    answers.write_text(
        json.dumps(
            {
                "case_id": "re2-tt-9001",
                "dataset": "re2-tt",
                "service": "ts-route-service",
                "fault": "cpu",
                "indicator": "cpu",
                "answer_in_candidates": True,
                "indicator_in_candidates": True,
                "n_candidate_services": 4,
                "n_candidate_indicators": 8,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    # 包含中文推理文本的 UTF-8 预测文件（在 Windows GBK 默认编码下会触发解码失败，除非强制 PYTHONUTF8=1）
    (out_dir / "baro.jsonl").write_text(
        json.dumps(
            {
                "case_id": "re2-tt-9001",
                "ranks": ["ts-route-service"],
                "reasoning": "中文遥测推理与特殊符号→：✅",
                "stop_reason": "completed",
                "usage": {"wall_time_s": 1.2, "total_tokens": 0, "cost_usd": 0.0, "tool_calls": 1, "steps": 0},
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    ns = argparse.Namespace(
        split="dev",
        methods=["baro"],
        cases=["re2-tt-9001"],
        out_dir=str(out_dir),
        answers=str(answers),
    )
    assert run_phase2.cmd_evaluate(ns) == 0
    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["methods"]["baro"]["ac1_hits"] == 1
    assert not (out_dir / "dev.answers.jsonl").exists()


def test_evaluate_refuses_to_read_answers_when_predictions_missing_or_incomplete(synthetic_blind_env, tmp_path, monkeypatch):
    cfg = AppConfig(
        blind_root=synthetic_blind_env["blind_root"],
        split_file=synthetic_blind_env["split_file"],
        runs_dir=synthetic_blind_env["runs_dir"],
    )
    monkeypatch.setattr("eval.run_phase2.AppConfig.from_env", lambda: cfg)
    out_dir = tmp_path / "empty_eval"
    out_dir.mkdir()
    answers = tmp_path / "forbidden_answers.jsonl"
    answers.write_text("SHOULD_NOT_BE_READ\n", encoding="utf-8")

    read_orig = Path.read_text
    touched_answers = []

    def guard_read(self: Path, *args, **kwargs):
        if self == answers:
            touched_answers.append(self)
        return read_orig(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guard_read)

    # 1) 缺少预测文件：直接报错，绝不读取答案也不写出空 summary.json
    ns_missing = argparse.Namespace(
        split="dev",
        methods=["baro", "oneshot"],
        cases=["re2-tt-9001"],
        out_dir=str(out_dir),
        answers=str(answers),
    )
    with pytest.raises(FileNotFoundError):
        run_phase2.cmd_evaluate(ns_missing)
    assert not touched_answers
    assert not (out_dir / "summary.json").exists()

    # 2) 预测文件存在但缺少目标案例：同样在读取答案前直接报错
    (out_dir / "baro.jsonl").write_text("", encoding="utf-8")
    ns_incomplete = argparse.Namespace(
        split="dev",
        methods=["baro"],
        cases=["re2-tt-9001"],
        out_dir=str(out_dir),
        answers=str(answers),
    )
    with pytest.raises(ValueError, match="缺少"):
        run_phase2.cmd_evaluate(ns_incomplete)
    assert not touched_answers

    for rows in (
        [{"case_id": "re2-tt-9001"}],
        [{"case_id": "re2-tt-9001", "ranks": "ts-route-service"}],
        [{"case_id": "re2-tt-9001", "ranks": []}] * 2,
    ):
        (out_dir / "baro.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )
        with pytest.raises(ValueError):
            run_phase2.cmd_evaluate(ns_incomplete)
        assert not touched_answers


def test_zero_trace_recheck_rejects_existing_items_and_preserves_filters(synthetic_blind_env):
    from app.tools.evidence_builder import register_tool_evidence
    from app.tools.sandbox_worker import SandboxCaseEngine

    engine = SandboxCaseEngine(synthetic_blind_env["dev_case"])
    window = TimeWindow.model_validate({**engine.window, "inject_time": engine.inject_time})
    caller, callee = "ts-travel-service", "ts-route-service"
    assert engine.compare_call_edges(caller=caller, callee=callee)["n_edges"] > 0
    for tool, mod, svc, selectors in (
        ("compare_call_edges", "call_edges", None, {"caller": caller, "callee": callee}),
        ("trace_summary", "traces", callee, {}),
    ):
        item = EvidenceItem(
            evidence_id="ev_0001", case_id=engine.task["case_id"], step=1,
            tool_name=tool, service=svc, time_window=window, summary="零匹配",
            locator={"file": "traces.csv", "modality": mod, "zero_match": True, **selectors},
        )
        raw = engine.lookup_locator(item.locator.model_dump(), window.model_dump(), svc)
        assert raw["window_stats"]["matches"] > 0
        assert not run_phase2.verify_evidence_lookup(item.case_id, item, raw)[0]

    result = engine.compare_call_edges(caller=callee, callee=caller)
    assert result["n_edges"] == 0
    _, evidence, _ = register_tool_evidence(
        case_id=engine.task["case_id"], step=1, tool_name="compare_call_edges",
        tool_result=result, default_window=window, next_seq=1,
    )
    item = evidence[0]
    assert item.locator.caller == callee and item.locator.callee == caller
    raw = engine.lookup_locator(item.locator.model_dump(), window.model_dump())
    assert raw["window_stats"]["matches"] == 0
    assert run_phase2.verify_evidence_lookup(item.case_id, item, raw)[0]


def test_our_agent_over_budget_returns_empty_ranks_consistent_with_other_tracks(synthetic_blind_env, tmp_path):
    cfg = AppConfig(
        blind_root=synthetic_blind_env["blind_root"],
        split_file=synthetic_blind_env["split_file"],
        runs_dir=synthetic_blind_env["runs_dir"],
    )
    case_dir = synthetic_blind_env["dev_case"]

    over_model = _FakeModel([
        LLMResponse(
            content="超限响应",
            tool_calls=[LLMToolCall("t1", "compare_call_edges", "{}")],
            input_tokens=80,
            output_tokens=30,
            cost_usd=0.07,
        )
    ])
    pred = run_phase2._run_our_agent_case(
        case_dir,
        cfg,
        BudgetLimits(max_steps=5, max_tokens=100, max_cost_usd=0.05, max_duration_s=60.0),
        tmp_path / "traj_over",
        enable_call_edges=True,
        chat_model=over_model,
    )
    assert pred["stop_reason"] == "budget_exhausted"
    assert pred["ranks"] == []
    assert pred["usage"]["total_tokens"] == 110
    assert pred["usage"]["cost_usd"] == 0.07


def test_oneshot_empty_choices_preserves_incurred_tokens_and_cost(synthetic_blind_env, tmp_path, monkeypatch):
    from app.agent.llm import LiteLLMChatModel

    cfg = AppConfig(
        blind_root=synthetic_blind_env["blind_root"],
        split_file=synthetic_blind_env["split_file"],
        runs_dir=synthetic_blind_env["runs_dir"],
    )
    case_dir = synthetic_blind_env["dev_case"]

    fake_litellm = SimpleNamespace(
        completion=lambda **kwargs: SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=150, completion_tokens=30),
            choices=[],
        ),
        token_counter=lambda **kwargs: 150,
        model_cost={"provider/model": {"input_cost_per_token": 0.00001, "output_cost_per_token": 0.00002}},
        get_supported_openai_params=lambda model: ["max_tokens", "response_format"],
        completion_cost=lambda **kwargs: 0.0021,
    )
    monkeypatch.setitem(sys.modules, "litellm", fake_litellm)

    pred = run_phase2._run_oneshot_case(
        case_dir,
        cfg,
        BudgetLimits(max_steps=1, max_tokens=5000, max_cost_usd=0.5, max_duration_s=60.0),
        tmp_path / "traj_empty_choices",
        chat_model=LiteLLMChatModel(model="provider/model"),
    )
    assert pred["stop_reason"] == "error"
    assert pred["ranks"] == []
    assert pred["usage"]["steps"] == 1
    assert pred["usage"]["input_tokens"] == 150
    assert pred["usage"]["output_tokens"] == 30
    assert pred["usage"]["total_tokens"] == 180
    assert pred["usage"]["cost_usd"] == 0.0021
