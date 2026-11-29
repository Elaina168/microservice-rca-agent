"""FastAPI 应用与路由定义（触发诊断、SSE 实时事件流、运行历史与报告查询、证据原始回查）。"""
from __future__ import annotations

from contextlib import asynccontextmanager
import re
from typing import Callable, Optional

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.api.case_registry import CaseAccessError, CaseNotFoundError, CaseSplitError
from app.api.service import ChatModelFactory, DiagnosisService
from app.config import AppConfig
from app.models import BudgetLimits
from app.storage.eval_summary import load_eval_summary


class CreateRunRequest(BaseModel):
    """创建诊断运行请求体。"""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    budgets: Optional[BudgetLimits] = None
    wait: bool = False


class CreateRemediationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str | None = Field(default=None, min_length=1, max_length=500)


class RemediationDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    approved: StrictBool
    comment: str = Field(default="", max_length=500)
    plan_version: int = Field(strict=True, ge=1)
    plan_sha256: str = Field(min_length=1, max_length=128)


def create_app(
    config: Optional[AppConfig] = None,
    *,
    chat_model_factory: Optional[ChatModelFactory] = None,
    dry_run_executor: Callable[[dict], str] | None = None,
    crash_hook: Callable[[str], None] | None = None,
) -> FastAPI:
    """创建并装配 FastAPI 实例（支持测试注入配置与 Mock 模型工厂）。"""
    cfg = config or AppConfig.from_env()
    svc = DiagnosisService(cfg, chat_model_factory=chat_model_factory)
    workflow = None
    conflict_type = None
    if cfg.database_url:
        # 轻量路径不依赖 PostgreSQL 或检索库。
        from app.agent.remediation_graph import RemediationConflict, RemediationWorkflow

        workflow = RemediationWorkflow(cfg.database_url, executor=dry_run_executor, crash_hook=crash_hook)
        conflict_type = RemediationConflict

    @asynccontextmanager
    async def lifespan(_api: FastAPI):
        if workflow is not None:
            workflow.setup()
        yield

    api = FastAPI(
        title="TrainTicket RCA Diagnosis Engine API",
        version="0.1.0",
        description="面向微服务故障定位的可回放诊断引擎与证据强溯源接口（Phase 1 · 路线 B）",
        lifespan=lifespan,
    )
    api.state.diagnosis_service = svc

    if conflict_type is not None:
        @api.exception_handler(conflict_type)
        def remediation_conflict(_request, exc):
            return JSONResponse(status_code=409, content={"detail": str(exc)})

    def require_workflow():
        if workflow is None:
            raise HTTPException(status_code=503, detail="当前部署未启用应急处置。")
        return workflow

    @api.post("/api/runs/{run_id}/remediation")
    def create_remediation(run_id: str, body: CreateRemediationRequest | None = None) -> dict:
        engine = require_workflow()
        try:
            run = svc.get_run(run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if run is None:
            raise HTTPException(status_code=404, detail="指定的诊断运行不存在。")
        report = svc.get_report(run_id)
        if run.status != "completed" or report is None or not report.service_rankings:
            raise HTTPException(status_code=409, detail="诊断尚未生成带证据的候选报告。")
        return engine.create(run=run, report=report, evidence=svc.list_evidence(run_id), query=body.query if body else None)

    @api.get("/api/runs/{run_id}/remediation")
    def get_remediation(run_id: str) -> dict:
        engine = require_workflow()
        if not re.fullmatch(r"[a-zA-Z0-9_-]{4,80}", run_id):
            raise HTTPException(status_code=400, detail="非法的 run_id 格式。")
        result = engine.get(engine.id_for_run(run_id))
        if result is None:
            raise HTTPException(status_code=404, detail="该运行尚未生成应急处置方案。")
        return result

    @api.post("/api/remediations/{remediation_id}/decision")
    def decide_remediation(remediation_id: str, body: RemediationDecisionRequest) -> dict:
        engine = require_workflow()
        if not re.fullmatch(r"remediation_[a-zA-Z0-9_-]{4,80}", remediation_id):
            raise HTTPException(status_code=404, detail="指定的应急处置方案不存在。")
        result = engine.decide(remediation_id, **body.model_dump())
        if result is None:
            raise HTTPException(status_code=404, detail="指定的应急处置方案不存在。")
        return result

    @api.get("/api/remediations/{remediation_id}/runbook/{chunk_id}")
    def get_remediation_chunk(remediation_id: str, chunk_id: str) -> dict:
        engine = require_workflow()
        if not re.fullmatch(r"remediation_[a-zA-Z0-9_-]{4,80}", remediation_id):
            raise HTTPException(status_code=404, detail="指定的应急处置方案不存在。")
        chunk = engine.chunk(remediation_id, chunk_id)
        if chunk is None:
            raise HTTPException(status_code=404, detail="此方案未引用指定的 Runbook 条款。")
        return chunk

    @api.get("/api/health")
    def health() -> dict:
        return {"status": "ok", "config": cfg.public_summary()}

    @api.get("/api/eval/summary")
    def eval_summary() -> dict:
        try:
            return load_eval_summary()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail=f"离线评测归档文件缺失: {exc.filename}") from exc

    @api.get("/api/cases")
    def list_cases() -> dict:
        if not cfg.live_enabled:
            return {"cases": []}
        try:
            return {"cases": svc.registry.list_cases()}
        except CaseSplitError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @api.post("/api/runs", status_code=201)
    def create_run(body: CreateRunRequest) -> dict:
        try:
            rec = svc.start_run(case_id=body.case_id, budgets=body.budgets, wait=body.wait)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except CaseAccessError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except CaseNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return rec.model_dump()

    @api.get("/api/runs")
    def list_runs() -> dict:
        return {"runs": [r.model_dump() for r in svc.list_runs()]}

    @api.get("/api/runs/{run_id}")
    def get_run(run_id: str) -> dict:
        try:
            rec = svc.get_run(run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if rec is None:
            raise HTTPException(status_code=404, detail="指定的诊断运行不存在")
        return rec.model_dump()

    @api.get("/api/runs/{run_id}/events")
    def get_run_events(
        run_id: str,
        after_seq: int = Query(default=0, ge=0),
    ) -> dict:
        try:
            rec = svc.get_run(run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if rec is None:
            raise HTTPException(status_code=404, detail="指定的诊断运行不存在")
        events = svc.get_events(run_id, after_seq=after_seq)
        return {
            "run_id": run_id,
            "status": rec.status,
            "events": [e.model_dump() for e in events],
        }

    @api.get("/api/runs/{run_id}/events/stream")
    async def stream_run_events(
        run_id: str,
        after_seq: int = Query(default=0, ge=0),
        last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        try:
            rec = svc.get_run(run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if rec is None:
            raise HTTPException(status_code=404, detail="指定的诊断运行不存在")

        resume_seq = after_seq
        if last_event_id and last_event_id.isdigit():
            resume_seq = max(resume_seq, int(last_event_id))

        return StreamingResponse(
            svc.stream_sse(run_id, after_seq=resume_seq),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @api.get("/api/runs/{run_id}/report")
    def get_run_report(run_id: str) -> dict:
        try:
            rec = svc.get_run(run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if rec is None:
            raise HTTPException(status_code=404, detail="指定的诊断运行不存在")
        report = svc.get_report(run_id)
        if report is None:
            if rec.status == "running":
                raise HTTPException(status_code=409, detail="诊断运行尚未结束，报告暂未生成")
            raise HTTPException(status_code=404, detail="该诊断运行未生成有效报告")
        return report.model_dump()

    @api.get("/api/runs/{run_id}/evidence")
    def list_run_evidence(run_id: str) -> dict:
        try:
            rec = svc.get_run(run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if rec is None:
            raise HTTPException(status_code=404, detail="指定的诊断运行不存在")
        items = svc.list_evidence(run_id)
        return {"run_id": run_id, "evidence": [item.model_dump() for item in items]}

    @api.get("/api/runs/{run_id}/evidence/{evidence_id}")
    def get_evidence_raw_slice(run_id: str, evidence_id: str) -> dict:
        try:
            rec = svc.get_run(run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if rec is None:
            raise HTTPException(status_code=404, detail="指定的诊断运行不存在")
        try:
            raw_slice = svc.lookup_evidence_raw(run_id, evidence_id)
        except (ValueError, CaseAccessError, CaseNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except CaseSplitError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        if raw_slice is None:
            raise HTTPException(status_code=404, detail="本次运行中不存在指定的 evidence_id")
        return raw_slice.model_dump()

    return api


app = create_app()
