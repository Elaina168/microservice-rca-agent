"""路线 B 只读工具层测试：同 traceID 调用边关联、覆盖度缺失标注、防注入包裹、预算裁剪与隔离回查。"""
from __future__ import annotations

import json
from pathlib import Path

from app.models import EvidenceItem, TimeWindow
from app.tools.evidence_builder import register_tool_evidence
from app.tools.sandbox import CaseSandboxSession, lookup_raw_evidence, query_case_once, truncate_tool_result


def test_compare_call_edges_joins_strictly_within_same_trace_and_flags_missing_fields(synthetic_blind_env):
    dev_case = synthetic_blind_env["dev_case"]
    outputs = query_case_once(
        dev_case,
        [
            {"tool": "compare_call_edges", "args": {}},
            {"tool": "trace_summary", "args": {"service": "ts-route-service"}},
        ],
    )
    edge_res, trace_res = outputs

    # 1) 验证跨服务调用边仅包含真实同 traceID 边，跨 trace 的 s_collision 绝不误连为 food -> seat
    edge_pairs = {(e["caller"], e["callee"]) for e in edge_res["edges"]}
    assert ("ts-admin-travel-service", "ts-travel-service") in edge_pairs
    assert ("ts-travel-service", "ts-route-service") in edge_pairs
    assert ("ts-food-service", "ts-seat-service") not in edge_pairs

    # 2) 验证覆盖度统计与路线 B 缺失证据显式标注
    cov = edge_res["coverage"]
    assert cov["dashboard_span_count"] == 0
    assert cov["has_status_code"] is False
    assert cov["resolved_parent_links"] < cov["nonempty_parent_spans"]
    notes_joined = " ".join(edge_res["missing_evidence_notes"])
    assert "ts-ui-dashboard" in notes_joined
    assert "statusCode" in notes_joined
    assert "路线 B" in notes_joined

    # 3) 验证 trace_summary 准确反映注入前后延迟跳升且保留代表性 Span 行号
    assert trace_res["dashboard_span_count"] == 0
    assert trace_res["has_status_code"] is False
    route_row = trace_res["rows"][0]
    assert route_row["service"] == "ts-route-service"
    assert route_row["after"]["p95_ms"] > route_row["before"]["p95_ms"] * 10
    assert route_row["representative_span"]["csv_line"] >= 2


def test_log_observation_wrapping_and_error_non_echo(synthetic_blind_env):
    dev_case = synthetic_blind_env["dev_case"]
    secret_probe = "/secret/raw/ts-route-service_cpu/1/answers.jsonl"
    outputs = query_case_once(
        dev_case,
        [
            {"tool": "search_logs", "args": {"pattern": "saturated|timeout"}},
            {"tool": "get_metric", "args": {"name": secret_probe}},
            {"tool": secret_probe, "args": {}},
        ],
    )
    log_res = outputs[0]
    assert log_res["matches"] == 3
    wire_logs = json.dumps(log_res, ensure_ascii=False)
    # 伪造的 <|im_start|> 标签已被中和，且原文包裹在 [OBSERVATION_DATA] 内
    assert "<|im_start|>" not in wire_logs
    assert "[OBSERVATION_DATA]" in wire_logs

    # 非法查询必须报错且绝不回显传入的敏感路径字符串
    assert "error" in outputs[1]
    assert "error" in outputs[2]
    assert secret_probe not in json.dumps(outputs[1:], ensure_ascii=False)


def test_budget_truncation_preserves_locators_and_raw_lookup_works(synthetic_blind_env):
    dev_case = synthetic_blind_env["dev_case"]
    with CaseSandboxSession(dev_case, max_chars=900) as session:
        metric_res = session.call_tool("get_metric", {"name": "ts-route-service_cpu", "points": 60})
        log_res = session.call_tool("search_logs", {"service": "ts-route-service"})
        edge_res = session.call_tool("compare_call_edges", {})

    win = TimeWindow(start=1706026670, end=1706026730, inject_time=1706026700)
    seq = 1
    _, m_evs, seq = register_tool_evidence(
        case_id=dev_case.name, step=1, tool_name="get_metric", tool_result=metric_res, default_window=win, next_seq=seq
    )
    _, l_evs, seq = register_tool_evidence(
        case_id=dev_case.name, step=2, tool_name="search_logs", tool_result=log_res, default_window=win, next_seq=seq
    )
    _, e_evs, seq = register_tool_evidence(
        case_id=dev_case.name, step=3, tool_name="compare_call_edges", tool_result=edge_res, default_window=win, next_seq=seq
    )

    all_evs: list[EvidenceItem] = m_evs + l_evs + e_evs
    assert len(all_evs) >= 3

    for ev in all_evs:
        raw_slice = lookup_raw_evidence(dev_case, "run_test_01", ev)
        assert raw_slice.case_id == dev_case.name
        if not ev.locator.zero_match:
            assert len(raw_slice.records) >= 1

    # 验证超小字符预算裁剪仍保留至少 1 条记录与完整 locator
    big = {
        "rows": [{"id": i, "text": "x" * 200, "locator": {"file": "traces.csv", "csv_lines": [i + 2]}} for i in range(20)],
        "missing_evidence_notes": ["重要缺失说明不可裁剪"],
    }
    capped = truncate_tool_result(big, max_chars=500)
    assert capped["truncated"] is True
    assert len(capped["rows"]) >= 1
    assert "locator" in capped["rows"][0]
    assert capped["missing_evidence_notes"] == ["重要缺失说明不可裁剪"]
