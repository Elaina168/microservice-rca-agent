"""三态熔断器（CLOSED/OPEN/HALF_OPEN）与主备模型降级封装。

重要边界约束：
- 仅用于在线诊断服务容错；Phase 2 离线公平对照评测脚本严禁启用备模型切换。
- 严格保留四维硬预算（Token/费用/耗时/步数）：`ModelBudgetError` 与已计费的
  `ModelResponseError` 永不触发静默重试或备模型切换，且降级调用共享剩余耗时预算。
"""
from __future__ import annotations

from dataclasses import dataclass, field
import threading
import time
from typing import Any, Callable, Literal, Optional

from app.agent.llm import (
    ChatModel,
    CompletionBudget,
    LLMResponse,
    ModelBudgetError,
    ModelResponseError,
)

CircuitState = Literal["closed", "open", "half_open"]
ClockFn = Callable[[], float]


@dataclass
class BreakerTransition:
    from_state: CircuitState
    to_state: CircuitState
    reason: str
    at_monotonic: float


class CircuitBreaker:
    """线程安全的三态熔断器（CLOSED -> OPEN -> HALF_OPEN -> CLOSED/OPEN）。"""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        cooldown_s: float = 30.0,
        clock: ClockFn = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold 必须 >= 1")
        if cooldown_s <= 0:
            raise ValueError("cooldown_s 必须 > 0")
        self.failure_threshold = failure_threshold
        self.cooldown_s = cooldown_s
        self._clock = clock
        self._lock = threading.Lock()
        self._state: CircuitState = "closed"
        self._consecutive_failures = 0
        self._opened_at: Optional[float] = None
        self._probe_in_flight = False
        self._transitions: list[BreakerTransition] = []

    def _transition_locked(self, target: CircuitState, reason: str, now: float) -> None:
        if self._state != target:
            self._transitions.append(
                BreakerTransition(
                    from_state=self._state,
                    to_state=target,
                    reason=reason,
                    at_monotonic=now,
                )
            )
            self._state = target

    @property
    def state(self) -> CircuitState:
        with self._lock:
            now = self._clock()
            if self._state == "open" and self._opened_at is not None and (now - self._opened_at) >= self.cooldown_s:
                self._transition_locked("half_open", "cooldown_elapsed", now)
                self._probe_in_flight = False
            return self._state

    def acquire_primary(self) -> tuple[bool, bool]:
        """判断是否允许访问主模型。

        返回 `(allow_primary, is_half_open_probe)`。
        """
        with self._lock:
            now = self._clock()
            if self._state == "open":
                if self._opened_at is not None and (now - self._opened_at) >= self.cooldown_s:
                    self._transition_locked("half_open", "cooldown_elapsed", now)
                    self._probe_in_flight = True
                    return True, True
                return False, False
            if self._state == "half_open":
                if self._probe_in_flight:
                    return False, False
                self._probe_in_flight = True
                return True, True
            return True, False

    def record_success(self) -> None:
        with self._lock:
            now = self._clock()
            self._consecutive_failures = 0
            self._opened_at = None
            self._probe_in_flight = False
            self._transition_locked("closed", "probe_or_primary_succeeded", now)

    def record_failure(self, reason: str = "provider_error") -> None:
        with self._lock:
            now = self._clock()
            self._consecutive_failures += 1
            if self._state == "half_open":
                self._probe_in_flight = False
                self._opened_at = now
                self._transition_locked("open", f"half_open_probe_failed:{reason}", now)
                return
            if self._consecutive_failures >= self.failure_threshold:
                self._opened_at = now
                self._probe_in_flight = False
                self._transition_locked("open", f"failure_threshold_reached:{reason}", now)

    def snapshot(self) -> dict[str, Any]:
        current = self.state
        with self._lock:
            return {
                "state": current,
                "consecutive_failures": self._consecutive_failures,
                "failure_threshold": self.failure_threshold,
                "cooldown_s": self.cooldown_s,
                "transitions": [
                    {
                        "from": t.from_state,
                        "to": t.to_state,
                        "reason": t.reason,
                    }
                    for t in self._transitions
                ],
            }


@dataclass
class ResilientCallStats:
    primary_calls: int = 0
    primary_failures: int = 0
    fallback_calls: int = 0
    half_open_probes: int = 0
    route_history: list[str] = field(default_factory=list)


class ResilientChatModel:
    """带三态熔断器与备模型降级的 ChatModel 包装器（与主模型共享同一硬预算）。"""

    def __init__(
        self,
        *,
        primary: ChatModel,
        fallback: Optional[ChatModel] = None,
        breaker: Optional[CircuitBreaker] = None,
        clock: ClockFn = time.monotonic,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.breaker = breaker or CircuitBreaker(clock=clock)
        self._clock = clock
        self.model_name = primary.model_name
        self.stats = ResilientCallStats()

    def _invoke(
        self,
        model: ChatModel,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        remaining: CompletionBudget,
        kwargs: dict[str, Any],
    ) -> LLMResponse:
        if kwargs:
            return model.complete(messages, tools, remaining=remaining, **kwargs)
        return model.complete(messages, tools, remaining=remaining)

    def _call_fallback(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        remaining: CompletionBudget,
        route_label: str,
        kwargs: dict[str, Any],
        original_error: Optional[Exception] = None,
    ) -> LLMResponse:
        if self.fallback is None:
            if original_error is not None:
                raise original_error
            raise RuntimeError("主模型熔断打开且未配置备模型")
        if remaining.timeout_s <= 0:
            raise ModelBudgetError("达到耗时硬预算上限，无法切换到备模型", request_started=True)
        self.stats.fallback_calls += 1
        self.stats.route_history.append(route_label)
        return self._invoke(self.fallback, messages, tools, remaining=remaining, kwargs=kwargs)

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        remaining: CompletionBudget,
        **kwargs: Any,
    ) -> LLMResponse:
        allow_primary, is_probe = self.breaker.acquire_primary()
        if not allow_primary:
            return self._call_fallback(
                messages,
                tools,
                remaining=remaining,
                route_label="fallback_breaker_open",
                kwargs=kwargs,
            )

        started = self._clock()
        self.stats.primary_calls += 1
        if is_probe:
            self.stats.half_open_probes += 1
        try:
            response = self._invoke(self.primary, messages, tools, remaining=remaining, kwargs=kwargs)
            self.breaker.record_success()
            self.stats.route_history.append("primary_half_open_probe" if is_probe else "primary")
            return response
        except (ModelBudgetError, ModelResponseError):
            # 硬预算耗尽或已产生实际计费的畸形回执绝不静默重试或切备模型。
            if is_probe:
                self.breaker.record_failure("probe_budget_or_response_error")
            raise
        except Exception as exc:
            self.stats.primary_failures += 1
            self.breaker.record_failure(type(exc).__name__)
            elapsed = max(0.0, self._clock() - started)
            fallback_budget = CompletionBudget(
                tokens=remaining.tokens,
                cost_usd=remaining.cost_usd,
                timeout_s=max(0.0, remaining.timeout_s - elapsed),
            )
            return self._call_fallback(
                messages,
                tools,
                remaining=fallback_budget,
                route_label="fallback_after_primary_error",
                kwargs=kwargs,
                original_error=exc,
            )
