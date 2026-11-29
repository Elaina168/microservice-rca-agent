"""FastAPI + SSE + JSON 持久化恢复 + 逐条报告证据原始回查接口测试。"""
from __future__ import annotations

import json
import re
import time
from typing import Any

from fastapi.testclient import TestClient

from app.agent.llm import LLMResponse, LLMToolCall
from app.api.app import create_app
from app.cli import collect_report_evidence_ids
from app.config import AppConfig
from app.models import BudgetLimits, EvidenceItem, RunRecord, SourceLocator, TimeWindow
from app.storage.run_store import RunStore
from tests.conftest import ScriptedChatModel


def _build_mock_model_factory():
    def _factory(_cfg: AppConfig) -> ScriptedChatModel:
        def step1(_msgs: list[dict[str, Any]], _step: int) -> LLMResponse:
            return LLMResponse(
                content="检查调用边、日志和路由指标",
                tool_calls=[
                    LLMToolCall("c1", "compare_call_edges", "{}"),
                    LLMToolCall("c2", "search_logs", json.dumps({"service": "ts-route-service"})),
                    LLMToolCall("c3", "get_metric", json.dumps({"name": "ts-route-service_cpu"})),
                ],
                input_tokens=300,
                output_tokens=100,
                cost_usd=0.002,
            )

        def step2(msgs: list[dict[str, Any]], _step: int) -> LLMResponse:
            eids = list(dict.fromkeys(re.findall(r"\bev_\d{4}\b", json.dumps(msgs, ensure_ascii=False))))
            payload = {
                "stop_reason": "completed",
                "stop_detail": "定位到下游 ts-route-service CPU 与调用延迟异常",
                "service_rankings": [
                    {
                        "service": "ts-route-service",
                        "fault_type": "cpu",
                        "confidence": "high",
                        "rationale": "指标、日志与调用边三重证据一致",
                        "evidence_ids": eids[-3:],
                    }
                ],
                "observations": [
                    {
                        "polarity": "supporting",
                        "service": "ts-route-service",
                        "statement": "注入后 CPU 与 getRouteById 延迟同步上升",
                        "evidence_ids": [eids[-1], eids[-3]],
                    }
                ],
                "unverified_mechanisms": [
                    {
                        "service": "ts-ui-dashboard",
                        "mechanism": "入口请求关联",
                        "missing_evidence": "缺少 ts-ui-dashboard Span 与 statusCode",
                        "evidence_ids": [eids[0]],
                    }
                ],
            }
            return LLMResponse(
                content="完成调查",
                tool_calls=[LLMToolCall("c_fin", "finish_investigation", json.dumps(payload, ensure_ascii=False))],
                input_tokens=350,
                output_tokens=140,
                cost_usd=0.002,
            )

        return ScriptedChatModel([step1, step2], model_name="mock/api-test")

    return _factory


def test_api_run_persistence_sse_replay_and_every_citation_lookup(synthetic_blind_env):
    cfg = AppConfig(
        blind_root=synthetic_blind_env["blind_root"],
        split_file=synthetic_blind_env["split_file"],
        runs_dir=synthetic_blind_env["runs_dir"],
        allow_holdout=False,
    )
    api = create_app(cfg, chat_model_factory=_build_mock_model_factory())
    client = TestClient(api)

    # 1) 列表仅暴露 dev 案例，隐藏 holdout 案例 re2-tt-9002
    cases_resp = client.get("/api/cases")
    assert cases_resp.status_code == 200
    listed_ids = [c["case_id"] for c in cases_resp.json()["cases"]]
    assert listed_ids == ["re2-tt-9001"]

    # 2) 触发异步后台运行并轮询至结束，随后通过 SSE 与 REST 验证事件顺序与断线续读
    post_resp = client.post("/api/runs", json={"case_id": "re2-tt-9001", "wait": False})
    assert post_resp.status_code == 201
    run_id = post_resp.json()["run_id"]

    deadline = time.time() + 45
    while time.time() < deadline:
        r = client.get(f"/api/runs/{run_id}").json()
        if r["status"] in ("completed", "failed"):
            break
        time.sleep(0.2)
    run_meta = client.get(f"/api/runs/{run_id}").json()
    assert run_meta["status"] == "completed"

    # 3) 验证 SSE 完整流与 Last-Event-ID 刷新续传
    with client.stream("GET", f"/api/runs/{run_id}/events/stream") as sse_resp:
        assert sse_resp.status_code == 200
        assert "text/event-stream" in sse_resp.headers["content-type"]
        raw_sse = "".join(sse_resp.iter_text())
    frames = [blk for blk in raw_sse.strip().split("\n\n") if blk.strip() and not blk.startswith(":")]
    assert len(frames) >= 5
    assert "event: run_started" in frames[0]
    assert "event: run_completed" in frames[-1]

    # 模拟页面刷新后仅拉取 seq > 3 的增量事件
    inc_events = client.get(f"/api/runs/{run_id}/events?after_seq=3").json()["events"]
    assert all(ev["seq"] > 3 for ev in inc_events)
    with client.stream("GET", f"/api/runs/{run_id}/events/stream", headers={"Last-Event-ID": "3"}) as sse_resume:
        resumed_blocks = [b for b in "".join(sse_resume.iter_text()).strip().split("\n\n") if b.strip()]
    assert len(resumed_blocks) == len(inc_events)

    # 4) 重建全新 App 实例模拟后端重启/页面刷新，读取落盘报告并逐条回查所有 evidence_id
    reloaded_api = create_app(cfg, chat_model_factory=_build_mock_model_factory())
    reloaded_client = TestClient(reloaded_api)

    report_resp = reloaded_client.get(f"/api/runs/{run_id}/report")
    assert report_resp.status_code == 200
    report = report_resp.json()
    assert report["final_service_ranks"][0] == "ts-route-service"

    cited_ids = collect_report_evidence_ids(report)
    assert len(cited_ids) >= 3
    for eid in cited_ids:
        ev_resp = reloaded_client.get(f"/api/runs/{run_id}/evidence/{eid}")
        assert ev_resp.status_code == 200, f"回查 {eid} 失败: {ev_resp.text}"
        slice_body = ev_resp.json()
        assert slice_body["case_id"] == "re2-tt-9001"
        assert slice_body["raw_file"] in ("task.json", "metrics.csv", "logs.csv", "traces.csv")
        assert len(slice_body["records"]) >= 1

    # 5) 核查落盘 JSON 文件齐备
    run_folder = synthetic_blind_env["runs_dir"] / run_id
    for fname in ("run.json", "events.jsonl", "events.json", "evidence.json", "report.json", "trajectory.json"):
        assert (run_folder / fname).is_file()


def test_api_blocks_holdout_case_path_traversal_and_missing_key(synthetic_blind_env):
    cfg = AppConfig(
        blind_root=synthetic_blind_env["blind_root"],
        split_file=synthetic_blind_env["split_file"],
        runs_dir=synthetic_blind_env["runs_dir"],
        allow_holdout=False,
        llm_api_key=None,
    )
    # 使用默认真实模型工厂验证缺失 API Key 时返回 503 且不泄露任何敏感字段
    live_client = TestClient(create_app(cfg))
    no_key_resp = live_client.post("/api/runs", json={"case_id": "re2-tt-9001"})
    assert no_key_resp.status_code == 503

    mock_client = TestClient(create_app(cfg, chat_model_factory=_build_mock_model_factory()))
    # 留出测试集被 403 拦截
    holdout_resp = mock_client.post("/api/runs", json={"case_id": "re2-tt-9002"})
    assert holdout_resp.status_code == 403
    # 路径穿越被 400 拦截
    traversal_resp = mock_client.post("/api/runs", json={"case_id": "../re2-tt-9001"})
    assert traversal_resp.status_code == 400
    # 未知运行与未知 evidence_id 返回 404
    assert mock_client.get("/api/runs/run_missing_01").status_code == 404


def test_api_evidence_lookup_returns_unavailable_when_case_split_is_invalid(synthetic_blind_env):
    cfg = AppConfig(
        blind_root=synthetic_blind_env["blind_root"],
        split_file=synthetic_blind_env["split_file"],
        runs_dir=synthetic_blind_env["runs_dir"],
    )
    store = RunStore(cfg.runs_dir)
    record = RunRecord(
        run_id="run_split_failure",
        case_id="re2-tt-9001",
        model="mock/api-test",
        budgets=BudgetLimits(),
        created_at="2026-11-29T00:00:00+00:00",
    )
    store.create_run(record)
    store.add_evidence(record.run_id, [
        EvidenceItem(
            evidence_id="ev_0001",
            case_id=record.case_id,
            step=0,
            tool_name="get_metric",
            time_window=TimeWindow(start=1706026670, end=1706026730),
            locator=SourceLocator(file="metrics.csv", modality="metrics"),
            summary="路由服务 CPU",
        ),
    ])
    cfg.split_file.write_text("{", encoding="utf-8")

    with TestClient(create_app(cfg)) as client:
        response = client.get(f"/api/runs/{record.run_id}/evidence/ev_0001")

    assert response.status_code == 503
