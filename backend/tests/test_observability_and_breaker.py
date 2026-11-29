"""Langfuse 观测适配器、三态熔断器与主备降级模型单元测试。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.agent.circuit_breaker import CircuitBreaker, ResilientChatModel
from app.agent.llm import (
    CompletionBudget,
    LLMResponse,
    LiteLLMChatModel,
    ModelBudgetError,
    ModelResponseError,
)
from app.agent.observability import (
    LangfuseTraceObserver,
    NoopTraceObserver,
    create_trace_observer,
)
from app.api.service import default_chat_model_factory
from app.config import AppConfig
from app.models import (
    BudgetLimits,
    FinalReport,
    InvestigationEvent,
    ObservationClaim,
    RankChange,
    RankedService,
    RunUsage,
)


class _FakeTrace:
    def __init__(self, kwargs: dict[str, Any]) -> None:
        self.init_kwargs = kwargs
        self.generations: list[dict[str, Any]] = []
        self.spans: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []

    def generation(self, **kwargs: Any) -> None:
        self.generations.append(kwargs)

    def span(self, **kwargs: Any) -> None:
        self.spans.append(kwargs)

    def event(self, **kwargs: Any) -> None:
        self.events.append(kwargs)

    def update(self, **kwargs: Any) -> None:
        self.updates.append(kwargs)


class _FakeLangfuseClient:
    def __init__(self) -> None:
        self.traces: list[_FakeTrace] = []
        self.flushed = 0

    def trace(self, **kwargs: Any) -> _FakeTrace:
        t = _FakeTrace(kwargs)
        self.traces.append(t)
        return t

    def flush(self) -> None:
        self.flushed += 1


class _StubModel:
    def __init__(self, name: str, outcomes: list[LLMResponse | Exception], *, clock_advance: float = 0.0, clock_box: list[float] | None = None) -> None:
        self.model_name = name
        self._outcomes = list(outcomes)
        self.calls: list[CompletionBudget] = []
        self._clock_advance = clock_advance
        self._clock_box = clock_box

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        remaining: CompletionBudget,
        **kwargs: Any,
    ) -> LLMResponse:
        self.calls.append(remaining)
        if self._clock_box is not None and self._clock_advance:
            self._clock_box[0] += self._clock_advance
        outcome = self._outcomes.pop(0) if self._outcomes else LLMResponse(content=f"ok:{self.model_name}")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_langfuse_observer_noop_without_keys():
    obs = create_trace_observer(public_key=None, secret_key=None)
    assert isinstance(obs, NoopTraceObserver)
    assert obs.enabled is False
    # 无密钥调用全流程零异常、零外部依赖
    obs.start_run(run_id="r1", case_id="re2-tt-0001", model="mock", mode="live", budgets=BudgetLimits())
    obs.finish_run(run_id="r1", status="completed")


def test_langfuse_observer_records_trace_spans_generations_and_failure_tags():
    client = _FakeLangfuseClient()
    obs = create_trace_observer(public_key="pk", secret_key="sk", client=client)
    assert isinstance(obs, LangfuseTraceObserver)
    assert obs.enabled is True

    obs.start_run(
        run_id="run_test_1",
        case_id="re2-tt-0001",
        model="openai/gpt-4o-mini",
        mode="live",
        budgets=BudgetLimits(),
    )
    events = [
        InvestigationEvent(
            seq=1,
            run_id="run_test_1",
            case_id="re2-tt-0001",
            timestamp="2026-01-01T00:00:00Z",
            event_type="step_planned",
            step=1,
            payload={
                "planned_tools": ["rank_anomalies"],
                "thought": "先看指标异常排序",
                "input_tokens": 500,
                "output_tokens": 120,
                "cost_usd": 0.0012,
            },
        ),
        InvestigationEvent(
            seq=2,
            run_id="run_test_1",
            case_id="re2-tt-0001",
            timestamp="2026-01-01T00:00:01Z",
            event_type="tool_called",
            step=1,
            payload={"tool": "rank_anomalies", "args": {"top_k": 5}, "ok": True, "new_evidence_ids": ["ev_0001"]},
        ),
        InvestigationEvent(
            seq=3,
            run_id="run_test_1",
            case_id="re2-tt-0001",
            timestamp="2026-01-01T00:00:02Z",
            event_type="duplicate_call_intercepted",
            step=2,
            payload={"tool": "rank_anomalies"},
        ),
        InvestigationEvent(
            seq=4,
            run_id="run_test_1",
            case_id="re2-tt-0001",
            timestamp="2026-01-01T00:00:03Z",
            event_type="citation_intercepted",
            step=2,
            payload={"reason": "missing_ev_id"},
        ),
    ]
    for ev in events:
        obs.on_event(ev)

    report = FinalReport(
        run_id="run_test_1",
        case_id="re2-tt-0001",
        stop_reason="completed",
        stop_detail="done",
        baseline_service_ranks=["ts-order-service"],
        final_service_ranks=["ts-order-service"],
        rank_changes=[RankChange(service="ts-order-service", baseline_rank=1, final_rank=1, delta=0, direction="unchanged")],
        service_rankings=[
            RankedService(
                rank=1,
                service="ts-order-service",
                fault_type="cpu",
                confidence="high",
                rationale="ts-order-service CPU 持续满载（ev_0001）",
                evidence_ids=["ev_0001"],
            )
        ],
        observations=[
            ObservationClaim(
                service="ts-order-service",
                polarity="supporting",
                statement="ts-order-service CPU 均值飙升（ev_0001）",
                evidence_ids=["ev_0001"],
            )
        ],
    )
    obs.finish_run(run_id="run_test_1", status="completed", report=report, usage=RunUsage(steps_used=2, total_tokens=620))

    assert len(client.traces) == 1
    tr = client.traces[0]
    assert tr.init_kwargs["id"] == "run_test_1"
    assert len(tr.generations) == 1
    assert tr.generations[0]["usage"]["input"] == 500
    assert tr.generations[0]["usage"]["total_cost"] == pytest.approx(0.0012)
    assert len(tr.spans) == 1
    assert tr.spans[0]["name"] == "tool:rank_anomalies"
    assert tr.spans[0]["output"]["evidence_ids"] == ["ev_0001"]
    assert len(tr.events) == 2
    assert len(tr.updates) == 1
    tags = tr.updates[0]["tags"]
    assert "guardrail:duplicate_call" in tags
    assert "guardrail:citation_intercepted" in tags
    assert "stop_reason:completed" in tags
    assert client.flushed == 1


def test_fallback_credentials_are_explicit_for_remote_and_isolated_for_local():
    cfg = AppConfig(
        llm_model="openai/primary",
        llm_api_key="test-primary-only",
        llm_api_base="https://primary.example.invalid/v1",
        fallback_llm_model="openai/backup",
        fallback_llm_api_base="https://backup.example.invalid/v1",
    )
    with pytest.raises(RuntimeError, match="RCA_FALLBACK_LLM_API_KEY"):
        default_chat_model_factory(cfg)
    explicit = default_chat_model_factory(cfg.model_copy(update={"fallback_llm_api_key": "test-backup-only"}))
    assert explicit.fallback.api_key == "test-backup-only"
    local = default_chat_model_factory(cfg.model_copy(update={"fallback_llm_api_base": "http://127.0.0.1:8001/v1"}))
    assert local.fallback.api_key and local.fallback.api_key != cfg.llm_api_key
    with pytest.raises(RuntimeError, match="RCA_FALLBACK_LLM_API_KEY"):
        default_chat_model_factory(cfg.model_copy(update={"fallback_llm_api_base": "https://localhost.example.invalid/v1"}))


def test_circuit_breaker_full_lifecycle_and_budget_preservation():
    now = [100.0]
    clock = lambda: now[0]
    breaker = CircuitBreaker(failure_threshold=2, cooldown_s=30.0, clock=clock)
    primary = _StubModel(
        "primary-model",
        outcomes=[
            ConnectionError("503 upstream"),
            TimeoutError("gateway timeout"),
            RuntimeError("probe still down"),
            LLMResponse(content="primary recovered"),
        ],
        clock_advance=2.5,
        clock_box=now,
    )
    fallback = _StubModel(
        "fallback-model",
        outcomes=[
            LLMResponse(content="fb-1"),
            LLMResponse(content="fb-2"),
            LLMResponse(content="fb-open"),
            LLMResponse(content="fb-after-failed-probe"),
        ],
    )
    resilient = ResilientChatModel(primary=primary, fallback=fallback, breaker=breaker, clock=clock)
    budget = CompletionBudget(tokens=4000, cost_usd=0.20, timeout_s=10.0)

    # 1) 第 1 次主模型失败 -> 仍为 closed，但切备模型且扣除主模型已耗 2.5s 预算
    r1 = resilient.complete([], [], remaining=budget)
    assert r1.content == "fb-1"
    assert breaker.state == "closed"
    assert fallback.calls[-1].timeout_s == pytest.approx(7.5)

    # 2) 第 2 次主模型失败 -> 达到阈值，熔断打开 (open)，本次仍切备模型
    r2 = resilient.complete([], [], remaining=budget)
    assert r2.content == "fb-2"
    assert breaker.state == "open"
    assert len(primary.calls) == 2

    # 3) 冷却期内直接走备模型，不再打主模型
    now[0] += 10.0
    r3 = resilient.complete([], [], remaining=budget)
    assert r3.content == "fb-open"
    assert len(primary.calls) == 2
    assert resilient.stats.route_history[-1] == "fallback_breaker_open"

    # 4) 冷却期满进入 half_open 试探，试探失败重新回到 open 并走备模型
    now[0] += 25.0
    assert breaker.state == "half_open"
    r4 = resilient.complete([], [], remaining=budget)
    assert r4.content == "fb-after-failed-probe"
    assert breaker.state == "open"
    assert len(primary.calls) == 3

    # 5) 再次冷却期满，half_open 试探成功 -> 自动关闭熔断回到 closed
    now[0] += 31.0
    r5 = resilient.complete([], [], remaining=budget)
    assert r5.content == "primary recovered"
    assert breaker.state == "closed"
    assert resilient.stats.route_history[-1] == "primary_half_open_probe"
    snap = breaker.snapshot()
    assert [t["to"] for t in snap["transitions"]] == ["open", "half_open", "open", "half_open", "closed"]


def test_resilient_model_never_bypasses_hard_budget_errors():
    primary = _StubModel(
        "primary-model",
        outcomes=[
            ModelBudgetError("token cap hit"),
            ModelResponseError("malformed json after billing", input_tokens=200, output_tokens=50, cost_usd=0.01),
        ],
    )
    fallback = _StubModel("fallback-model", outcomes=[LLMResponse(content="should never run")])
    resilient = ResilientChatModel(primary=primary, fallback=fallback)
    budget = CompletionBudget(tokens=4000, cost_usd=0.20, timeout_s=10.0)

    with pytest.raises(ModelBudgetError):
        resilient.complete([], [], remaining=budget)
    with pytest.raises(ModelResponseError):
        resilient.complete([], [], remaining=budget)
    assert fallback.calls == []
    assert resilient.stats.fallback_calls == 0


def test_chat_model_factory_wires_fallback_only_when_configured_and_phase2_stays_single_model():
    cfg_single = AppConfig(llm_model="openai/gpt-4o-mini", llm_api_key="test-key")
    m_single = default_chat_model_factory(cfg_single)
    assert isinstance(m_single, LiteLLMChatModel)
    assert cfg_single.public_summary()["fallback_enabled"] is False
    assert cfg_single.public_summary()["langfuse_enabled"] is False

    cfg_fb = AppConfig(
        llm_model="openai/gpt-4o-mini",
        llm_api_key="test-key",
        fallback_llm_model="openai/gpt-4o",
        fallback_llm_api_key="test-backup-key",
        langfuse_public_key="pk-test",
        langfuse_secret_key="sk-test",
    )
    m_fb = default_chat_model_factory(cfg_fb)
    assert isinstance(m_fb, ResilientChatModel)
    assert m_fb.fallback is not None
    assert m_fb.fallback.model_name == "openai/gpt-4o"
    assert m_fb.fallback.api_key == "test-backup-key"
    pub = cfg_fb.public_summary()
    assert pub["fallback_enabled"] is True
    assert pub["langfuse_enabled"] is True
    assert "sk-test" not in str(pub)
    assert "test-key" not in str(pub)

    # 确认 Phase 2 公平对照评测脚本未引入主备切换逻辑
    phase2_src = Path(__file__).resolve().parents[1].joinpath("eval", "run_phase2.py").read_text(encoding="utf-8")
    assert "ResilientChatModel" not in phase2_src
    assert "fallback_llm_model" not in phase2_src
