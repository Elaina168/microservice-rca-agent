"""统一大模型工具调用接口与 LiteLLM 计费封装（兼容离线 Mock 注入）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
import json
import math
import os
from queue import Empty, Queue
from threading import Event, Thread
import time
from typing import Any, Optional, Protocol


class ModelBudgetError(RuntimeError):
    """剩余预算无法覆盖下一次模型调用。"""

    def __init__(self, message: str, *, request_started: bool = False) -> None:
        super().__init__(message)
        self.request_started = request_started


class ModelResponseError(RuntimeError):
    """模型已返回带计费信息的回执，但响应体结构缺失或无法解析（保留实际用量）。"""

    def __init__(
        self,
        message: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: Optional[float] = None,
    ) -> None:
        super().__init__(message)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cost_usd = cost_usd


@dataclass(frozen=True)
class CompletionBudget:
    tokens: int
    cost_usd: float
    timeout_s: float


@dataclass
class LLMToolCall:
    """单条工具调用请求。"""

    call_id: str
    name: str
    raw_arguments: str


@dataclass
class LLMResponse:
    """模型单步响应及 Token/费用统计。"""

    content: str = ""
    tool_calls: list[LLMToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: Optional[float] = 0.0


class ChatModel(Protocol):
    """供 LangGraph 状态机调用的抽象聊天模型协议。"""

    model_name: str

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        remaining: CompletionBudget,
    ) -> LLMResponse:
        ...


class LiteLLMChatModel:
    """基于 LiteLLM 的真实大模型客户端（与 RCAEval 官方参考 Agent 保持相同计费口径）。"""

    def __init__(
        self,
        *,
        model: str,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
        temperature: float = 0.0,
        input_cost_per_1m: Optional[float] = None,
        output_cost_per_1m: Optional[float] = None,
    ) -> None:
        # 当配置了自定义 OpenAI 兼容网关且模型名未带提供商前缀时，自动补齐 openai/ 前缀
        if api_base and "/" not in model:
            self.model_name = f"openai/{model}"
        else:
            self.model_name = model
        self.api_key = api_key
        self.api_base = api_base
        self.temperature = temperature
        self.input_cost_per_1m = input_cost_per_1m
        self.output_cost_per_1m = output_cost_per_1m

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        remaining: CompletionBudget,
        tool_choice: Optional[Any] = None,
        response_format: Optional[dict[str, Any]] = None,
    ) -> LLMResponse:
        deadline = time.monotonic() + remaining.timeout_s
        request_started = Event()
        result: Queue[LLMResponse | Exception] = Queue(maxsize=1)

        # 同时约束本地预检和供应商请求，冷启动阻塞时也能按预算停手。
        def request() -> None:
            try:
                result.put(
                    self._complete(
                        messages,
                        tools,
                        remaining,
                        deadline,
                        request_started,
                        tool_choice=tool_choice,
                        response_format=response_format,
                    )
                )
            except Exception as exc:
                result.put(exc)

        Thread(target=request, daemon=True).start()
        try:
            response = result.get(timeout=max(0.0, deadline - time.monotonic()))
        except Empty as exc:
            raise ModelBudgetError(
                "达到耗时硬预算上限，模型调用已停止等待", request_started=request_started.is_set()
            ) from exc
        if isinstance(response, Exception):
            raise response
        return response

    def _complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        remaining: CompletionBudget,
        deadline: float,
        request_started: Event,
        *,
        tool_choice: Optional[Any] = None,
        response_format: Optional[dict[str, Any]] = None,
    ) -> LLMResponse:
        os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
        import litellm

        # 用模型分词估算并给模板留出余量，分词不可用时按字节折算。
        counter = getattr(litellm, "token_counter", None)
        token_count = None
        if counter is not None:
            try:
                count_kwargs: dict[str, Any] = {"model": self.model_name, "messages": messages}
                if tools:
                    count_kwargs["tools"] = tools
                token_count = counter(**count_kwargs)
            except (ValueError, LookupError, RuntimeError, TypeError):
                token_count = None
        if token_count is not None:
            prompt_reserve = math.ceil(token_count * 1.15) + 64
        else:
            byte_count = len(json.dumps([messages, tools], ensure_ascii=False).encode("utf-8"))
            prompt_reserve = (byte_count + 1) // 2 + 64 + 8 * (len(messages) + len(tools))
        output_cap = remaining.tokens - prompt_reserve
        if output_cap < 1:
            raise ModelBudgetError("剩余 Token 硬预算不足以容纳输入和输出")

        explicit_rates = self.input_cost_per_1m is not None and self.output_cost_per_1m is not None
        info = litellm.model_cost.get(self.model_name)
        if info is None:
            provider, _, name = self.model_name.partition("/")
            base_info = litellm.model_cost.get(name, {})
            if base_info.get("litellm_provider") == provider:
                info = base_info
        info = info or {}
        if explicit_rates:
            input_rate = self.input_cost_per_1m / 1_000_000
            output_rate = self.output_cost_per_1m / 1_000_000
        elif self.api_base or self.input_cost_per_1m is not None or self.output_cost_per_1m is not None:
            raise ModelBudgetError("费用硬预算需要分别配置网关模型的输入和输出单价")
        else:
            input_rate = info.get("input_cost_per_token")
            output_rate = info.get("output_cost_per_token")
        if any(rate is None or not math.isfinite(rate) or rate < 0 for rate in (input_rate, output_rate)):
            raise ModelBudgetError("模型单价未知或无效，无法保证费用硬预算")

        in_price = Decimal(str(input_rate))
        out_price = Decimal(str(output_rate))
        # 按未命中缓存计费，并覆盖可能更高的长上下文、缓存写入或推理单价。
        if not explicit_rates:
            in_price = max(in_price, *(Decimal(str(info.get(key) or 0)) for key in (
                "input_cost_per_token_above_128k_tokens", "cache_creation_input_token_cost",
                "cache_read_input_token_cost",
            )))
            out_price = max(out_price, *(Decimal(str(info.get(key) or 0)) for key in (
                "output_cost_per_token_above_128k_tokens", "output_cost_per_reasoning_token",
            )))
        after_prompt = Decimal(str(remaining.cost_usd)) - prompt_reserve * in_price
        if after_prompt < out_price:
            raise ModelBudgetError("剩余费用硬预算不足以容纳输入和输出")
        if out_price:
            output_cap = min(output_cap, int(after_prompt / out_price))
        if info.get("max_output_tokens"):
            output_cap = min(output_cap, info["max_output_tokens"])

        supported = litellm.get_supported_openai_params(self.model_name) or ()
        if "max_tokens" in supported:
            limit_key = "max_tokens"
        elif "max_completion_tokens" in supported:
            limit_key = "max_completion_tokens"
        else:
            raise ModelBudgetError("模型不支持可执行的 Token 输出上限")
        kwargs: dict[str, Any] = {
            "model": self.model_name,
            "messages": messages,
            limit_key: output_cap,
            "num_retries": 0,
            "drop_params": False,
        }
        if tools:
            kwargs["tools"] = tools
        if tool_choice is not None and "tool_choice" in supported:
            kwargs["tool_choice"] = tool_choice
        if response_format is not None and "response_format" in supported:
            kwargs["response_format"] = response_format
        if "max_retries" in supported:
            kwargs["max_retries"] = 0
        if "temperature" in supported:
            kwargs["temperature"] = self.temperature
        if self.api_key:
            kwargs["api_key"] = self.api_key
        if self.api_base:
            kwargs["api_base"] = self.api_base

        time_left = deadline - time.monotonic()
        if time_left <= 0:
            raise ModelBudgetError("达到耗时硬预算上限，未发出模型请求")
        request_started.set()
        try:
            response = litellm.completion(**kwargs, timeout=time_left)
        except (TimeoutError, getattr(litellm, "Timeout", TimeoutError)) as exc:
            raise ModelBudgetError(
                "达到耗时硬预算上限，模型调用已停止等待", request_started=True
            ) from exc
        usage = getattr(response, "usage", None)
        in_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
        out_tok = int(getattr(usage, "completion_tokens", 0) or 0)

        cost: Optional[float] = None
        if usage is None:
            cost = None
        elif explicit_rates:
            cost = float(in_tok * in_price + out_tok * out_price)
        else:
            try:
                cost = float(litellm.completion_cost(completion_response=response))
            except Exception:
                cost = None

        choices = getattr(response, "choices", None) or []
        if not choices or getattr(choices[0], "message", None) is None:
            raise ModelResponseError(
                "模型回执缺少有效的 choices/message 内容",
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_usd=cost,
            )
        msg = choices[0].message
        raw_tcs = getattr(msg, "tool_calls", None) or []
        try:
            parsed_tcs = [
                LLMToolCall(
                    call_id=str(tc.id),
                    name=str(tc.function.name),
                    raw_arguments=str(tc.function.arguments or "{}"),
                )
                for tc in raw_tcs
            ]
        except Exception as exc:
            raise ModelResponseError(
                f"模型回执 tool_calls 结构解析失败: {exc}",
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_usd=cost,
            ) from exc
        return LLMResponse(
            content=str(msg.content or ""),
            tool_calls=parsed_tcs,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=cost,
        )
