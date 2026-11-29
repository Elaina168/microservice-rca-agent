"""诊断运行编排、实时 SSE 事件广播与原始遥测证据回查服务。"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import threading
from typing import AsyncIterator, Callable, Optional
from urllib.parse import urlsplit
import uuid

from app.agent.circuit_breaker import CircuitBreaker, ResilientChatModel
from app.agent.graph import InvestigationRunner
from app.agent.llm import ChatModel, LiteLLMChatModel
from app.agent.observability import TraceObserver, create_trace_observer
from app.api.case_registry import CaseRegistry
from app.config import AppConfig
from app.models import (
    BudgetLimits,
    EvidenceItem,
    FinalReport,
    InvestigationEvent,
    RawEvidenceSlice,
    RunRecord,
)
from app.storage.replay import RecordedReplay
from app.storage.run_store import RunStore
from app.tools.sandbox import lookup_raw_evidence

ChatModelFactory = Callable[[AppConfig], ChatModel]


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_chat_model_factory(cfg: AppConfig) -> ChatModel:
    """构建默认的真实大模型客户端；配置备模型时自动装配三态熔断降级包装。"""
    is_local = bool(cfg.llm_api_base and ("localhost" in cfg.llm_api_base or "127.0.0.1" in cfg.llm_api_base)) or cfg.llm_model.startswith("ollama/")
    if not cfg.llm_api_key and not is_local:
        raise RuntimeError("未检测到真实模型 API 凭据（请配置 RCA_LLM_API_KEY 或对应提供商环境变量）")
    primary = LiteLLMChatModel(
        model=cfg.llm_model,
        api_key=cfg.llm_api_key,
        api_base=cfg.llm_api_base,
        temperature=cfg.llm_temperature,
        input_cost_per_1m=cfg.llm_input_cost_per_1m,
        output_cost_per_1m=cfg.llm_output_cost_per_1m,
    )
    if not cfg.fallback_llm_model:
        return primary
    fb_base = cfg.fallback_llm_api_base if cfg.fallback_llm_api_base is not None else cfg.llm_api_base
    fb_key = cfg.fallback_llm_api_key
    fb_is_local = (
        urlsplit(fb_base).hostname in {"localhost", "127.0.0.1", "::1"}
        if fb_base else cfg.fallback_llm_model.startswith("ollama/")
    )
    if not fb_key and not fb_is_local:
        raise RuntimeError("配置了备模型但未检测到备模型 API 凭据（请配置 RCA_FALLBACK_LLM_API_KEY）")
    fallback = LiteLLMChatModel(
        model=cfg.fallback_llm_model,
        # 本机无鉴权端点显式使用占位值，防止 SDK 读取主模型提供商的环境密钥。
        api_key=fb_key or "local-no-auth",
        api_base=fb_base,
        temperature=cfg.llm_temperature,
        input_cost_per_1m=(
            cfg.fallback_llm_input_cost_per_1m
            if cfg.fallback_llm_input_cost_per_1m is not None
            else cfg.llm_input_cost_per_1m
        ),
        output_cost_per_1m=(
            cfg.fallback_llm_output_cost_per_1m
            if cfg.fallback_llm_output_cost_per_1m is not None
            else cfg.llm_output_cost_per_1m
        ),
    )
    return ResilientChatModel(
        primary=primary,
        fallback=fallback,
        breaker=CircuitBreaker(
            failure_threshold=cfg.circuit_breaker_failure_threshold,
            cooldown_s=cfg.circuit_breaker_cooldown_s,
        ),
    )


class _LiveSubscribers:
    """跨线程安全的单运行 SSE 订阅队列管理。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[Optional[InvestigationEvent]]]]] = {}

    def register(
        self,
        run_id: str,
        loop: asyncio.AbstractEventLoop,
    ) -> asyncio.Queue[Optional[InvestigationEvent]]:
        q: asyncio.Queue[Optional[InvestigationEvent]] = asyncio.Queue()
        with self._lock:
            self._subs.setdefault(run_id, []).append((loop, q))
        return q

    def unregister(
        self,
        run_id: str,
        q: asyncio.Queue[Optional[InvestigationEvent]],
    ) -> None:
        with self._lock:
            items = self._subs.get(run_id, [])
            self._subs[run_id] = [(lp, iq) for lp, iq in items if iq is not q]
            if not self._subs[run_id]:
                self._subs.pop(run_id, None)

    def publish(self, run_id: str, event: Optional[InvestigationEvent]) -> None:
        with self._lock:
            targets = list(self._subs.get(run_id, []))
        for loop, q in targets:
            try:
                loop.call_soon_threadsafe(q.put_nowait, event)
            except RuntimeError:
                pass


def format_sse_event(event: InvestigationEvent) -> str:
    """将结构化事件编码为标准 SSE 帧（携带 id 与 event 类型，便于断线续传）。"""
    data_str = json.dumps(event.model_dump(), ensure_ascii=False)
    return f"id: {event.seq}\nevent: {event.event_type}\ndata: {data_str}\n\n"


class DiagnosisService:
    """封装案例校验、后台/同步诊断运行、SSE 流式推送与证据回查的应用服务。"""

    def __init__(
        self,
        config: AppConfig,
        *,
        chat_model_factory: Optional[ChatModelFactory] = None,
        trace_observer: Optional[TraceObserver] = None,
    ) -> None:
        self.config = config
        self.registry = CaseRegistry(
            blind_root=config.blind_root,
            split_file=config.split_file,
            allow_holdout=config.allow_holdout,
        )
        self.store = RunStore(config.runs_dir)
        self.replay = RecordedReplay.load()
        self.chat_model_factory = chat_model_factory or default_chat_model_factory
        self.trace_observer = trace_observer or create_trace_observer(
            public_key=config.langfuse_public_key,
            secret_key=config.langfuse_secret_key,
            host=config.langfuse_host,
        )
        self._broker = _LiveSubscribers()
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="rca-worker")

    def default_budgets(self) -> BudgetLimits:
        return BudgetLimits(
            max_steps=self.config.default_max_steps,
            max_tokens=self.config.default_max_tokens,
            max_cost_usd=self.config.default_max_cost_usd,
            max_duration_s=self.config.default_max_duration_s,
        )

    def start_run(
        self,
        *,
        case_id: str,
        budgets: Optional[BudgetLimits] = None,
        wait: bool = False,
    ) -> RunRecord:
        if not self.config.live_enabled:
            raise RuntimeError("当前部署仅提供录制回放")
        case_dir = self.registry.resolve_case_dir(case_id)
        chat_model = self.chat_model_factory(self.config)
        active_budgets = budgets or self.default_budgets()

        ts_tag = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        run_id = f"run_{case_id}_{ts_tag}_{uuid.uuid4().hex[:6]}"
        record = RunRecord(
            run_id=run_id,
            case_id=case_id,
            mode="live",
            status="running",
            model=chat_model.model_name,
            budgets=active_budgets,
            created_at=_utc_iso(),
        )
        self.store.create_run(record)

        def _execute() -> None:
            self.trace_observer.start_run(
                run_id=run_id,
                case_id=case_id,
                model=chat_model.model_name,
                mode="live",
                budgets=active_budgets,
            )

            def _on_event(evt: InvestigationEvent) -> None:
                self.trace_observer.on_event(evt)
                # 完成事件由存储层在归档后落盘，再由服务广播。
                if evt.event_type == "run_completed":
                    return
                self.store.append_event(evt)
                self._broker.publish(run_id, evt)

            def _on_evidence(items: list[EvidenceItem]) -> None:
                self.store.add_evidence(run_id, items)

            runner = InvestigationRunner(
                chat_model=chat_model,
                budgets=active_budgets,
                runtime=self.config.sandbox_runtime,
                wsl_distro=self.config.wsl_distro,
                sandbox_timeout_s=self.config.sandbox_timeout_s,
                tool_max_chars=self.config.tool_max_chars,
                event_sink=_on_event,
                evidence_sink=_on_evidence,
            )
            try:
                report, events, evidence_map, usage = runner.run(run_id=run_id, case_dir=case_dir)
                done_rec = record.model_copy(
                    update={
                        "status": "completed",
                        "stop_reason": report.stop_reason,
                        "stop_detail": report.stop_detail,
                        "usage": usage,
                        "completed_at": _utc_iso(),
                    }
                )
                self.store.finalize_run(
                    record=done_rec,
                    events=events,
                    evidence_map=evidence_map,
                    report=report,
                )
                self.trace_observer.finish_run(
                    run_id=run_id,
                    status="completed",
                    report=report,
                    usage=usage,
                )
                self._broker.publish(run_id, events[-1])
            except Exception as exc:
                existing_events = self.store.get_events(run_id)
                fail_evt = InvestigationEvent(
                    seq=len(existing_events) + 1,
                    run_id=run_id,
                    case_id=case_id,
                    timestamp=_utc_iso(),
                    event_type="run_failed",
                    step=existing_events[-1].step if existing_events else 0,
                    payload={"error": "诊断运行执行异常"},
                )
                fail_rec = record.model_copy(
                    update={
                        "status": "failed",
                        "completed_at": _utc_iso(),
                        "error_message": str(exc)[:300],
                    }
                )
                self.store.finalize_run(
                    record=fail_rec,
                    events=existing_events + [fail_evt],
                    evidence_map=self.store.get_evidence_map(run_id),
                    report=None,
                )
                self.trace_observer.finish_run(
                    run_id=run_id,
                    status="failed",
                    error=str(exc),
                )
                self._broker.publish(run_id, fail_evt)
            finally:
                self._broker.publish(run_id, None)

        if wait:
            _execute()
            finished = self.store.get_run(run_id)
            assert finished is not None
            return finished

        self._executor.submit(_execute)
        return record

    async def stream_sse(self, run_id: str, *, after_seq: int = 0) -> AsyncIterator[str]:
        """先回放已落盘历史事件，若任务仍在运行则继续实时推送新增事件直至结束。"""
        if run_id == self.replay.run.run_id:
            for evt in self.get_events(run_id, after_seq=after_seq):
                yield format_sse_event(evt)
            return
        loop = asyncio.get_running_loop()
        queue = self._broker.register(run_id, loop)
        try:
            persisted = self.store.get_events(run_id, after_seq=after_seq)
            last_seq = after_seq
            terminal_seen = False
            for evt in persisted:
                last_seq = max(last_seq, evt.seq)
                if evt.event_type in ("run_completed", "run_failed"):
                    terminal_seen = True
                yield format_sse_event(evt)

            current_run = self.store.get_run(run_id)
            if terminal_seen or current_run is None or current_run.status in ("completed", "failed"):
                # 再补读一次尾部以防并发切换瞬间遗漏最后一帧
                tail = self.store.get_events(run_id, after_seq=last_seq)
                for evt in tail:
                    yield format_sse_event(evt)
                return

            while True:
                try:
                    live_evt = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    refreshed = self.store.get_run(run_id)
                    if refreshed is None or refreshed.status in ("completed", "failed"):
                        for evt in self.store.get_events(run_id, after_seq=last_seq):
                            yield format_sse_event(evt)
                        break
                    continue

                if live_evt is None:
                    for evt in self.store.get_events(run_id, after_seq=last_seq):
                        yield format_sse_event(evt)
                    break
                if live_evt.seq <= last_seq:
                    continue
                last_seq = live_evt.seq
                yield format_sse_event(live_evt)
                if live_evt.event_type in ("run_completed", "run_failed"):
                    break
        finally:
            self._broker.unregister(run_id, queue)

    def get_run(self, run_id: str) -> Optional[RunRecord]:
        if run_id == self.replay.run.run_id:
            return self.replay.run
        return self.store.get_run(run_id)

    def list_runs(self) -> list[RunRecord]:
        return [self.replay.run, *self.store.list_runs()]

    def get_events(self, run_id: str, *, after_seq: int = 0) -> list[InvestigationEvent]:
        if run_id == self.replay.run.run_id:
            return [event for event in self.replay.events if event.seq > after_seq]
        return self.store.get_events(run_id, after_seq=after_seq)

    def get_report(self, run_id: str) -> Optional[FinalReport]:
        if run_id == self.replay.run.run_id:
            return self.replay.report
        return self.store.get_report(run_id)

    def list_evidence(self, run_id: str) -> list[EvidenceItem]:
        if run_id == self.replay.run.run_id:
            return list(self.replay.evidence.values())
        return list(self.store.get_evidence_map(run_id).values())

    def lookup_evidence_raw(self, run_id: str, evidence_id: str) -> Optional[RawEvidenceSlice]:
        if run_id == self.replay.run.run_id:
            return self.replay.raw_slices.get(evidence_id)
        ev = self.store.get_evidence_item(run_id, evidence_id)
        if ev is None:
            return None
        case_dir = self.registry.resolve_case_dir(ev.case_id)
        return lookup_raw_evidence(
            case_dir=case_dir,
            run_id=run_id,
            evidence=ev,
            runtime=self.config.sandbox_runtime,
            wsl_distro=self.config.wsl_distro,
            timeout_s=self.config.sandbox_timeout_s,
        )
