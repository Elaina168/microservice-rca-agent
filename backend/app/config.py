"""应用运行配置加载模块。"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field


def _project_root() -> Path:
    # 定位仓库根目录（backend 的上一级目录）
    return Path(__file__).resolve().parents[2]


class AppConfig(BaseModel):
    """诊断服务全局配置（严禁序列化输出密钥）。"""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    project_root: Path = Field(default_factory=_project_root)
    blind_root: Path = Field(default_factory=lambda: _project_root() / ".phase0" / "blind" / "re2-tt")
    split_file: Path = Field(default_factory=lambda: _project_root() / "backend" / "eval" / "phase0-split.json")
    runs_dir: Path = Field(default_factory=lambda: _project_root() / "data" / "runs")
    allow_holdout: bool = False
    live_enabled: bool = True
    database_url: Optional[str] = Field(default=None, repr=False)

    # Linux/WSL 只读沙箱配置
    wsl_distro: str = Field(default_factory=lambda: os.environ.get("RCA_PHASE0_WSL_DISTRO", "Ubuntu-22.04"))
    sandbox_runtime: str = Field(
        default_factory=lambda: os.environ.get("RCA_PHASE0_RUNTIME", "/home/elaina/.cache/rca-phase0-runtime")
    )
    sandbox_timeout_s: int = 180
    tool_max_chars: int = 6000

    # 模型与计费配置
    llm_model: str = "openai/gpt-4o-mini"
    llm_api_key: Optional[str] = Field(default=None, repr=False)
    llm_api_base: Optional[str] = None
    llm_temperature: float = 0.0
    llm_input_cost_per_1m: Optional[float] = None
    llm_output_cost_per_1m: Optional[float] = None

    # 可选主备模型降级与三态熔断配置（仅用于在线服务，离线公平评测禁用）
    fallback_llm_model: Optional[str] = None
    fallback_llm_api_key: Optional[str] = Field(default=None, repr=False)
    fallback_llm_api_base: Optional[str] = None
    fallback_llm_input_cost_per_1m: Optional[float] = None
    fallback_llm_output_cost_per_1m: Optional[float] = None
    circuit_breaker_failure_threshold: int = 3
    circuit_breaker_cooldown_s: float = 30.0

    # 可选 Langfuse 轨迹观测（未配置密钥时零开销 No-op）
    langfuse_public_key: Optional[str] = Field(default=None, repr=False)
    langfuse_secret_key: Optional[str] = Field(default=None, repr=False)
    langfuse_host: Optional[str] = None

    # 默认硬预算上限
    default_max_steps: int = 10
    default_max_tokens: int = 32000
    default_max_cost_usd: float = 0.50
    default_max_duration_s: float = 180.0

    @classmethod
    def from_env(cls, dotenv_path: Optional[Path] = None) -> "AppConfig":
        """从根目录 .env（如存在）与环境变量加载配置。"""
        root = _project_root()
        env_file = dotenv_path or (root / ".env")
        if env_file.is_file():
            load_dotenv(env_file, override=False)

        def _opt_float(key: str) -> Optional[float]:
            raw = os.environ.get(key)
            return float(raw) if raw not in (None, "") else None

        api_key = (
            os.environ.get("RCA_LLM_API_KEY")
            or os.environ.get("LLM_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or os.environ.get("DEEPSEEK_API_KEY")
            or os.environ.get("GEMINI_API_KEY")
            or os.environ.get("ANTHROPIC_API_KEY")
        )
        api_base = (
            os.environ.get("RCA_LLM_API_BASE")
            or os.environ.get("LLM_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
        )
        model = (
            os.environ.get("RCA_LLM_MODEL")
            or os.environ.get("LLM_MODEL")
            or "openai/gpt-4o-mini"
        )
        blind_root = Path(os.environ["RCA_BLIND_ROOT"]) if os.environ.get("RCA_BLIND_ROOT") else (root / ".phase0" / "blind" / "re2-tt")
        split_file = Path(os.environ["RCA_SPLIT_FILE"]) if os.environ.get("RCA_SPLIT_FILE") else (root / "backend" / "eval" / "phase0-split.json")
        runs_dir = Path(os.environ["RCA_RUNS_DIR"]) if os.environ.get("RCA_RUNS_DIR") else (root / "data" / "runs")

        return cls(
            project_root=root,
            blind_root=blind_root,
            split_file=split_file,
            runs_dir=runs_dir,
            allow_holdout=os.environ.get("RCA_ALLOW_HOLDOUT", "").lower() in ("1", "true", "yes"),
            live_enabled=os.environ.get("RCA_LIVE_ENABLED", "true").lower() in ("1", "true", "yes"),
            database_url=os.environ.get("RCA_DATABASE_URL") or None,
            wsl_distro=os.environ.get("RCA_PHASE0_WSL_DISTRO", "Ubuntu-22.04"),
            sandbox_runtime=os.environ.get("RCA_PHASE0_RUNTIME", "/home/elaina/.cache/rca-phase0-runtime"),
            sandbox_timeout_s=int(os.environ.get("RCA_SANDBOX_TIMEOUT_S", "180")),
            tool_max_chars=int(os.environ.get("RCA_TOOL_MAX_CHARS", "6000")),
            llm_model=model,
            llm_api_key=api_key,
            llm_api_base=api_base,
            llm_temperature=float(os.environ.get("RCA_LLM_TEMPERATURE", "0.0")),
            llm_input_cost_per_1m=_opt_float("RCA_LLM_INPUT_COST_PER_1M"),
            llm_output_cost_per_1m=_opt_float("RCA_LLM_OUTPUT_COST_PER_1M"),
            fallback_llm_model=os.environ.get("RCA_FALLBACK_LLM_MODEL") or None,
            fallback_llm_api_key=os.environ.get("RCA_FALLBACK_LLM_API_KEY") or None,
            fallback_llm_api_base=os.environ.get("RCA_FALLBACK_LLM_API_BASE") or None,
            fallback_llm_input_cost_per_1m=_opt_float("RCA_FALLBACK_LLM_INPUT_COST_PER_1M"),
            fallback_llm_output_cost_per_1m=_opt_float("RCA_FALLBACK_LLM_OUTPUT_COST_PER_1M"),
            circuit_breaker_failure_threshold=int(os.environ.get("RCA_BREAKER_FAILURE_THRESHOLD", "3")),
            circuit_breaker_cooldown_s=float(os.environ.get("RCA_BREAKER_COOLDOWN_S", "30.0")),
            langfuse_public_key=os.environ.get("LANGFUSE_PUBLIC_KEY") or None,
            langfuse_secret_key=os.environ.get("LANGFUSE_SECRET_KEY") or None,
            langfuse_host=os.environ.get("LANGFUSE_HOST") or None,
            default_max_steps=int(os.environ.get("RCA_MAX_STEPS", "10")),
            default_max_tokens=int(os.environ.get("RCA_MAX_TOKENS", "32000")),
            default_max_cost_usd=float(os.environ.get("RCA_MAX_COST_USD", "0.50")),
            default_max_duration_s=float(os.environ.get("RCA_MAX_DURATION_S", "180.0")),
        )

    def public_summary(self) -> dict:
        """返回脱敏后的运行配置摘要，绝不暴露密钥或答案路径。"""
        return {
            "llm_model": self.llm_model,
            "has_api_key": bool(self.llm_api_key),
            "has_custom_api_base": bool(self.llm_api_base),
            "fallback_enabled": bool(self.fallback_llm_model),
            "langfuse_enabled": bool(self.langfuse_public_key and self.langfuse_secret_key),
            "allow_holdout": self.allow_holdout,
            "live_enabled": self.live_enabled,
            "remediation_enabled": bool(self.database_url),
            "tool_max_chars": self.tool_max_chars,
            "default_budgets": {
                "max_steps": self.default_max_steps,
                "max_tokens": self.default_max_tokens,
                "max_cost_usd": self.default_max_cost_usd,
                "max_duration_s": self.default_max_duration_s,
            },
        }
