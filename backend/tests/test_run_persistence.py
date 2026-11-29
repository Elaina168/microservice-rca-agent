"""验证实时事件推送与运行数据落盘之间的顺序。"""
from __future__ import annotations

import asyncio
import threading

import pytest
from fastapi.testclient import TestClient

from app.agent.llm import LLMResponse, LLMToolCall
from app.api.app import create_app
from app.config import AppConfig
from app.models import InvestigationEvent
from app.storage.run_store import RunStore
from tests.conftest import ScriptedChatModel


@pytest.mark.parametrize("failed", [False, True])
def test_terminal_sse_waits_for_final_persistence(synthetic_blind_env, monkeypatch, failed):
    def respond(_messages, _step):
        if failed:
            raise RuntimeError("测试运行失败")
        return LLMResponse(
            content="预算耗尽", tool_calls=[], input_tokens=250, output_tokens=50, cost_usd=0,
        )

    model = ScriptedChatModel([respond])
    config = AppConfig(
        blind_root=synthetic_blind_env["blind_root"],
        split_file=synthetic_blind_env["split_file"],
        runs_dir=synthetic_blind_env["runs_dir"],
        default_max_tokens=200,
    )
    service = create_app(config, chat_model_factory=lambda _: model).state.diagnosis_service
    finalizing = threading.Event()
    release = threading.Event()
    finalize = service.store.finalize_run
    publish = service._broker.publish
    published_terminal_states = []

    def gated_finalize(**kwargs):
        finalizing.set()
        if not release.wait(timeout=30):
            raise TimeoutError("未收到测试放行信号")
        finalize(**kwargs)

    def observe_publish(run_id, event):
        if event is not None and event.event_type in ("run_completed", "run_failed"):
            run = service.get_run(run_id)
            report = service.get_report(run_id)
            published_terminal_states.append((run.status, report is not None))
        publish(run_id, event)

    monkeypatch.setattr(service.store, "finalize_run", gated_finalize)
    monkeypatch.setattr(service._broker, "publish", observe_publish)
    run = service.start_run(case_id="re2-tt-9001")
    terminal = "run_failed" if failed else "run_completed"
    status = "failed" if failed else "completed"

    async def consume():
        stream = service.stream_sse(run.run_id)
        try:
            assert "event: run_started\n" in await asyncio.wait_for(anext(stream), timeout=30)
            assert await asyncio.to_thread(finalizing.wait, 30)
            assert service.get_run(run.run_id).status == "running"
            assert terminal not in [event.event_type for event in service.get_events(run.run_id)]
            release.set()
            frames = [frame async for frame in stream]
            assert f"event: {terminal}\n" in frames[-1]
            assert published_terminal_states == [(status, not failed)]
            assert [event.event_type for event in service.get_events(run.run_id)].count(terminal) == 1
        finally:
            release.set()
            await stream.aclose()

    asyncio.run(asyncio.wait_for(consume(), timeout=40))


def test_registered_evidence_is_queryable_live_and_survives_failure(synthetic_blind_env):
    release = threading.Event()

    def fail_after_registration(_messages, _step):
        if not release.wait(timeout=30):
            raise TimeoutError("未收到测试放行信号")
        raise RuntimeError("测试取证后运行失败")

    model = ScriptedChatModel([
        LLMResponse(
            content="查看路由指标",
            tool_calls=[LLMToolCall("metric", "get_metric", '{"name": "ts-route-service_cpu"}')],
            input_tokens=100,
            output_tokens=25,
            cost_usd=0,
        ),
        fail_after_registration,
    ])
    config = AppConfig(
        blind_root=synthetic_blind_env["blind_root"],
        split_file=synthetic_blind_env["split_file"],
        runs_dir=synthetic_blind_env["runs_dir"],
    )
    app = create_app(config, chat_model_factory=lambda _: model)
    service = app.state.diagnosis_service
    with TestClient(app) as client:
        run = service.start_run(case_id="re2-tt-9001")

        async def consume():
            baseline_ids = []
            tool_ids = []
            stream = service.stream_sse(run.run_id)
            try:
                async for frame in stream:
                    if frame.startswith(":"):
                        continue
                    event = InvestigationEvent.model_validate_json(frame.split("\ndata: ", 1)[1])
                    if event.event_type == "baseline_initialized":
                        baseline_ids = event.payload["registered_evidence_ids"]
                    if event.event_type == "evidence_registered":
                        tool_ids = [item["evidence_id"] for item in event.payload["items"]]
                        assert baseline_ids and tool_ids
                        assert service.get_run(run.run_id).status == "running"
                        saved_ids = {item.evidence_id for item in service.list_evidence(run.run_id)}
                        assert saved_ids == set(baseline_ids + tool_ids)
                        for eid in (baseline_ids[0], tool_ids[0]):
                            response = await asyncio.to_thread(client.get, f"/api/runs/{run.run_id}/evidence/{eid}")
                            assert response.status_code == 200
                            assert response.json()["records"]
                        release.set()
                    if event.event_type == "run_failed":
                        assert tool_ids
                        assert service.get_run(run.run_id).error_message == "测试取证后运行失败"
                        reloaded = RunStore(config.runs_dir).get_evidence_map(run.run_id)
                        assert set(reloaded) == set(baseline_ids + tool_ids)
                        return
                pytest.fail("未收到 run_failed SSE 事件")
            finally:
                release.set()
                await stream.aclose()

        asyncio.run(asyncio.wait_for(consume(), timeout=40))


def test_jsonl_replay_preserves_unicode_separators(tmp_path):
    store = RunStore(tmp_path)
    thought = "前\u0085中\u2028后\u2029末"
    for seq in (1, 2):
        store.append_event(InvestigationEvent(
            seq=seq,
            run_id="run_unicode",
            case_id="re2-tt-9001",
            timestamp="2026-11-29T00:00:00+00:00",
            event_type="step_planned",
            step=seq,
            payload={"thought": thought},
        ))

    [event] = RunStore(tmp_path).get_events("run_unicode", after_seq=1)
    assert event.seq == 2
    assert event.payload == {"thought": thought}
