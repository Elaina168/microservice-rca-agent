"""统一大模型工具调用接口与 LiteLLM 计费封装（兼容离线 Mock 注入）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Protocol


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
        self._raw_model = model
        self.api_key = api_key
        self.api_base = api_base
        self.temperature = temperature
        self.input_cost_per_1m = input_cost_per_1m
        self.output_cost_per_1m = output_cost_per_1m

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> LLMResponse:
        import litellm

        litellm.drop_params = True
        kwargs: dict[str, Any] = {
            "model": self.model_name,
            "messages": messages,
            "tools": tools,
            "temperature": self.temperature,
        }
        if self.api_key:
            kwargs["api_key"] = self.api_key
        if self.api_base:
            kwargs["api_base"] = self.api_base

        response = litellm.completion(**kwargs)
        usage = getattr(response, "usage", None)
        in_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
        out_tok = int(getattr(usage, "completion_tokens", 0) or 0)

        cost: Optional[float] = None
        if self.input_cost_per_1m is not None or self.output_cost_per_1m is not None:
            in_price = self.input_cost_per_1m or 0.0
            out_price = self.output_cost_per_1m or 0.0
            cost = (in_tok * in_price + out_tok * out_price) / 1_000_000.0
        else:
            try:
                cost = float(litellm.completion_cost(completion_response=response))
            except Exception:
                cost = None

        msg = response.choices[0].message
        raw_tcs = getattr(msg, "tool_calls", None) or []
        parsed_tcs = [
            LLMToolCall(
                call_id=str(tc.id),
                name=str(tc.function.name),
                raw_arguments=str(tc.function.arguments or "{}"),
            )
            for tc in raw_tcs
        ]
        return LLMResponse(
            content=str(msg.content or ""),
            tool_calls=parsed_tcs,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=cost,
        )
