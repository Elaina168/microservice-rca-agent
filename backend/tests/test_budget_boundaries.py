import builtins
import sys
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from app.agent import llm
from app.agent.graph import InvestigationRunner
from app.models import BudgetLimits
from app.tools.sandbox import CaseSandboxSession


def test_provider_reserves_prompt_and_output_before_call(monkeypatch):
    calls = []

    def complete(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=20, completion_tokens=5),
            choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[]))],
        )

    fake = SimpleNamespace(
        completion=complete,
        model_cost={"provider/model": {
            "input_cost_per_token": 0.00001, "output_cost_per_token": 0.00002,
        }},
        get_supported_openai_params=lambda model: ["max_tokens", "tools", "max_retries"],
        completion_cost=lambda **kwargs: 0.0003,
    )
    monkeypatch.setitem(sys.modules, "litellm", fake)
    model = llm.LiteLLMChatModel(model="provider/model")
    messages = [{"role": "user", "content": "调查"}]
    tools = [{"type": "function", "function": {"name": "search_logs"}}]
    with pytest.raises(llm.ModelBudgetError, match="Token"):
        model.complete(messages, tools, remaining=llm.CompletionBudget(100, 1.0, 2.0))
    with pytest.raises(llm.ModelBudgetError, match="费用"):
        model.complete(messages, tools, remaining=llm.CompletionBudget(2500, 0.0001, 2.0))
    assert not calls

    model.complete(messages, tools, remaining=llm.CompletionBudget(2500, 0.01, 2.0))
    reservation = calls[0]["max_tokens"]
    assert 1 <= reservation <= int(0.01 / 0.00002)
    assert calls[0]["num_retries"] == 0
    assert calls[0]["max_retries"] == 0
    assert 0 < calls[0]["timeout"] <= 2


@pytest.mark.parametrize("limit_key", ["max_tokens", "max_completion_tokens"])
def test_provider_counts_large_prompt_and_only_sends_supported_retry_parameters(monkeypatch, limit_key):
    calls = []
    counted = []

    def count(**kwargs):
        counted.append(kwargs)
        return 4052

    def complete(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=4052, completion_tokens=30),
            choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[]))],
        )

    model = "provider/model"
    messages = [{"role": "user", "content": "真实规模的遥测摘要 " * 1400}]
    tools = [{"type": "function", "function": {"name": "search_logs"}}]
    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(
        completion=complete,
        token_counter=count,
        model_cost={model: {"input_cost_per_token": 0.000001, "output_cost_per_token": 0.000001}},
        get_supported_openai_params=lambda name: [limit_key, "tools"],
        completion_cost=lambda **kwargs: 0.004082,
    ))
    client = llm.LiteLLMChatModel(model=model)
    with pytest.raises(llm.ModelBudgetError, match="Token"):
        client.complete(messages, tools, remaining=llm.CompletionBudget(4600, 1, 2))
    assert not calls

    client.complete(messages, tools, remaining=llm.CompletionBudget(6000, 1, 2))
    assert counted[-1] == {"model": model, "messages": messages, "tools": tools}
    assert 4500 <= 6000 - calls[0][limit_key] <= 5000
    assert calls[0]["num_retries"] == 0 and "max_retries" not in calls[0]


def test_tokenizer_failure_uses_offline_estimate(monkeypatch):
    calls = []

    def unavailable(**kwargs):
        raise ValueError("tokenizer unavailable")

    def complete(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=30),
            choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[]))],
        )

    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(
        completion=complete,
        token_counter=unavailable,
        model_cost={},
        get_supported_openai_params=lambda model: ["max_tokens", "tools"],
    ))
    client = llm.LiteLLMChatModel(model="provider/model", input_cost_per_1m=1, output_cost_per_1m=1)
    client.complete(
        [{"role": "user", "content": "a" * 4000}], [],
        remaining=llm.CompletionBudget(3000, 1, 2),
    )
    assert 500 <= calls[0]["max_tokens"] <= 1500


@pytest.mark.parametrize("configured", [None, "False"])
def test_provider_import_is_deferred_and_price_map_defaults_to_local(monkeypatch, configured):
    if configured is None:
        monkeypatch.delenv("LITELLM_LOCAL_MODEL_COST_MAP", raising=False)
    else:
        monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", configured)
    imported = []
    original_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "litellm":
            import os

            imported.append(os.environ.get("LITELLM_LOCAL_MODEL_COST_MAP"))
            return SimpleNamespace(model_cost={})
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    client = llm.LiteLLMChatModel(model="provider/model")
    assert not imported
    with pytest.raises(llm.ModelBudgetError, match="费用"):
        client.complete([], [], remaining=llm.CompletionBudget(1000, 1, 2))
    assert imported == [configured if configured is not None else "True"]


def test_provider_requires_known_rates_and_enforces_deadline(monkeypatch):
    calls = []
    release = Event()
    finished = Event()

    def complete(**kwargs):
        calls.append(kwargs)
        release.wait(5)
        finished.set()

    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(
        completion=complete,
        model_cost={},
        get_supported_openai_params=lambda model: ["max_tokens", "tools"],
    ))
    remaining = llm.CompletionBudget(2500, 1, 0.05)
    with pytest.raises(llm.ModelBudgetError, match="费用"):
        llm.LiteLLMChatModel(model="provider/model").complete([], [], remaining=remaining)
    assert not calls

    client = llm.LiteLLMChatModel(model="provider/model", input_cost_per_1m=1, output_cost_per_1m=1)
    try:
        with pytest.raises(llm.ModelBudgetError, match="耗时"):
            client.complete([], [], remaining=remaining)
        assert len(calls) == 1 and not finished.is_set()
    finally:
        release.set()
    assert finished.wait(1)


def test_sandbox_stops_waiting_for_a_stalled_worker(tmp_path, monkeypatch):
    monkeypatch.setattr("app.tools.sandbox.build_sandbox_command", lambda *args, **kwargs: [
        sys.executable, "-c", "import sys,time; sys.stdin.readline(); time.sleep(30)",
    ])
    with CaseSandboxSession(tmp_path, timeout_s=0.1) as session:
        with pytest.raises(TimeoutError):
            session.call_tool("describe_case", {}, timeout_s=0.1)
        assert session._proc is None


def test_budget_expiry_before_first_observation_produces_empty_report(tmp_path, monkeypatch):
    monkeypatch.setattr("app.tools.sandbox.build_sandbox_command", lambda *args, **kwargs: [
        sys.executable, "-c", "import sys,time; sys.stdin.readline(); time.sleep(30)",
    ])
    runner = InvestigationRunner(
        chat_model=SimpleNamespace(model_name="mock/no-call"),
        budgets=BudgetLimits(max_duration_s=0.1),
    )
    report, events, evidence, usage = runner.run(run_id="run_early_budget", case_dir=Path(tmp_path))
    assert report.stop_reason == "budget_exhausted"
    assert not (report.service_rankings or report.observations or evidence)
    assert [event.event_type for event in events] == ["run_started", "budget_triggered", "run_completed"]
    assert usage.steps_used == 0
