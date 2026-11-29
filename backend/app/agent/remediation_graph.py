"""Runbook 证据绑定、LangGraph 人工审批和仅模拟的处置流程。"""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
import json
from typing import Callable, TypedDict

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from app.rag import REPLAY_QUERY, RunbookIndex
from app.storage.postgres import RemediationStore


class RemediationConflict(ValueError):
    """方案或审批决定已经变化。"""


class DryRunFailure(RuntimeError):
    """执行器已确认 Dry-Run 失败，可以持久化失败结果。"""


class RemediationState(TypedDict, total=False):
    run_id: str
    remediation_id: str
    target_service: str
    fault_type: str
    evidence_ids: list[str]
    restart_evidence_ids: list[str]
    query: str
    recorded_query: bool
    retrieval: dict
    plan: dict
    decision: dict


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _digest(*parts) -> str:
    # 固定 JSON 编码同时保留参数类型、字段顺序无关性和字段边界。
    encoded = json.dumps(parts, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _simulate(plan: dict) -> str:
    return f"已模拟 {plan['target_service']} 的候选 Pod 重启审批步骤，集群状态无变更。"


class RemediationWorkflow:
    def __init__(
        self, dsn: str, *, executor: Callable[[dict], str] | None = None,
        crash_hook: Callable[[str], None] | None = None,
    ):
        self.store = RemediationStore(dsn)
        self.index = RunbookIndex(dsn)
        self.executor = executor or _simulate
        self.crash_hook = crash_hook

    def setup(self) -> None:
        with self.store.locked("remediation:startup"):
            self.store.setup()
            self.index.setup()

    def _graph(self, conn):
        def retrieve_runbooks(state: RemediationState):
            retrieval = self.index.search(
                state["query"], fault_type=state["fault_type"], limit=10, replay=state["recorded_query"],
            )
            return {"retrieval": retrieval}

        def draft_plan(state: RemediationState):
            retrieval = state["retrieval"]
            chunks = retrieval["chunks"]
            restart = next(
                (chunk for chunk in chunks if chunk["action_type"] == "restart"
                 and chunk["risk_level"] == "high" and "mem" in chunk["fault_types"]),
                None,
            ) if state["restart_evidence_ids"] else None
            action = "restart" if restart else "measure"
            params: dict = {"mode": "dry_run"} if restart else {}
            recommendations = []
            if restart:
                params |= {"runbook_chunk_id": restart["chunk_id"], "evidence_ids": state["restart_evidence_ids"]}
                recommendations.append({
                    "text": "已观测到同一窗口的内存抬升和 OOM 日志。可提交候选 Pod 重启 Dry-Run，实际处置还需确认条款中的副本与回滚条件。",
                    "evidence_ids": state["restart_evidence_ids"], "chunk_id": restart["chunk_id"],
                })
            for chunk in [chunk for chunk in chunks if chunk["action_type"] == "measure" and chunk["risk_level"] == "low"][:3]:
                recommendations.append({
                    "text": f"下一步只读核查：{chunk['section_title']}。"
                            + ("" if restart else "当前证据不足以直接执行重启或回滚。"),
                    "evidence_ids": state["evidence_ids"], "chunk_id": chunk["chunk_id"],
                })
            version = 1
            return {"plan": {
                "remediation_id": state["remediation_id"], "run_id": state["run_id"],
                "retrieval_mode": retrieval["retrieval_mode"], "target_service": state["target_service"],
                "plan_version": version, "action_type": action, "canonical_params": params,
                "plan_sha256": _digest(state["run_id"], version, state["target_service"], action, params),
                "recommendations": recommendations, "created_at": _now(),
            }}

        def human_approval_gate(state: RemediationState):
            plan = state["plan"]
            decision = interrupt({"plan_version": plan["plan_version"], "plan_sha256": plan["plan_sha256"]})
            return {"decision": decision}

        def execute_dry_run_action(state: RemediationState):
            plan = state["plan"]
            fingerprint = _digest(plan["run_id"], plan["target_service"], plan["action_type"], plan["canonical_params"])
            if not self.store.claim(conn, plan, fingerprint):
                return {}
            if self.crash_hook:
                self.crash_hook("after_claim")
            try:
                detail = self.executor(plan)
            except DryRunFailure as exc:
                self.store.finish(conn, plan, "failed", str(exc))
            else:
                if self.crash_hook:
                    self.crash_hook("after_execute")
                self.store.finish(conn, plan, "succeeded", detail)
            return {}

        def finalize_audit(state: RemediationState):
            plan = state["plan"]
            ledger = self.store.ledger(conn, plan["remediation_id"], plan["plan_version"])
            status = ledger["status"] if ledger else ("rejected" if state.get("decision") else "informational")
            self.store.record(conn, plan["remediation_id"], "workflow_finalized", f"处置流程归档为 {status}。")
            return {}

        graph = StateGraph(RemediationState)
        graph.add_node("retrieve_runbooks", retrieve_runbooks)
        graph.add_node("draft_plan", draft_plan)
        graph.add_node("human_approval_gate", human_approval_gate)
        graph.add_node("execute_dry_run_action", execute_dry_run_action)
        graph.add_node("finalize_audit", finalize_audit)
        graph.add_edge(START, "retrieve_runbooks")
        graph.add_edge("retrieve_runbooks", "draft_plan")
        graph.add_conditional_edges("draft_plan", lambda state: "approval" if state["plan"]["action_type"] == "restart" else "finalize",
                                    {"approval": "human_approval_gate", "finalize": "finalize_audit"})
        graph.add_conditional_edges("human_approval_gate", lambda state: "execute" if state["decision"]["approved"] else "finalize",
                                    {"execute": "execute_dry_run_action", "finalize": "finalize_audit"})
        graph.add_edge("execute_dry_run_action", "finalize_audit")
        graph.add_edge("finalize_audit", END)
        return graph

    @contextmanager
    def _session(self, remediation_id: str):
        with self.store.locked(remediation_id) as conn, PostgresSaver.from_conn_string(self.store.dsn) as saver:
            yield conn, self._graph(conn).compile(checkpointer=saver), {"configurable": {"thread_id": remediation_id}}

    def _view(self, conn, state: dict) -> dict:
        plan = state["plan"]
        remediation_id = plan["remediation_id"]
        version = plan["plan_version"]
        decision = state.get("decision")
        ledger = self.store.ledger(conn, remediation_id, version)
        if ledger and ledger["status"] == "claimed":
            self.store.finish(conn, plan, "unknown_needs_reconcile", "已有认领但缺少执行结果。需要人工核对，系统未重试。")
            ledger = self.store.ledger(conn, remediation_id, version)
        if ledger:
            status = ledger["status"]
        elif plan["action_type"] == "measure":
            status = "informational"
        elif decision and not decision["approved"]:
            status = "rejected"
        else:
            status = "awaiting_approval"
        audit = [{"event": "plan_generated", "detail": f"方案版本 {version} 已锁定。", "at": plan["created_at"]}]
        if decision:
            audit.append({
                "event": "approved" if decision["approved"] else "rejected",
                "detail": decision["comment"],
                "at": decision["at"],
            })
        audit.extend(self.store.audit(conn, remediation_id))
        return {**plan, "status": status, "ledger": ledger, "audit": audit, "decision": decision}

    @staticmethod
    def id_for_run(run_id: str) -> str:
        return f"remediation_{run_id}"

    def create(self, *, run, report, evidence, query: str | None) -> dict:
        remediation_id = self.id_for_run(run.run_id)
        primary = report.service_rankings[0]
        registered = {item.evidence_id: item for item in evidence if item.case_id == run.case_id}
        evidence_ids = list(dict.fromkeys(eid for eid in primary.evidence_ids if eid in registered))
        if not evidence_ids:
            raise RemediationConflict("首位诊断候选缺少本案已登记的证据。")
        restart_ids = []
        if run.mode == "live" and report.stop_reason == "completed" and primary.fault_type == "mem" and primary.confidence == "high":
            metrics, oom = {}, {}
            for eid in evidence_ids:
                ev = registered[eid]
                if ev.service != primary.service or ev.locator.zero_match:
                    continue
                window = (ev.time_window.start, ev.time_window.end, ev.time_window.inject_time)
                if ev.tool_name == "get_metric" and ev.locator.column == f"{primary.service}_mem":
                    before = (ev.metrics_snapshot.get("before") or {}).get("p95")
                    after = (ev.metrics_snapshot.get("after") or {}).get("p95")
                    if isinstance(before, (int, float)) and isinstance(after, (int, float)) and 0 < before <= after / 1.5:
                        metrics[window] = eid
                if ev.tool_name == "search_logs" and ev.locator.pattern:
                    patterns = set(ev.locator.pattern.casefold().split("|"))
                    if patterns <= {"oomkilled", "outofmemoryerror"} and ev.metrics_snapshot.get("after", 0) > ev.metrics_snapshot.get("before", 0):
                        oom[window] = eid
            window = next((window for window in metrics if window in oom), None)
            if window:
                restart_ids = [metrics[window], oom[window]]
        recorded_query = run.case_id == "re2-tt-0009" and run.mode == "replay" and query is None
        if query is None:
            if recorded_query:
                query = REPLAY_QUERY
            elif restart_ids:
                query = "内存 OOM OOMKilled 候选 Pod 重启 前置条件 健康副本"
            else:
                query = "故障 " + primary.fault_type + " 微服务 只读 核查 指标 日志 调用链 观测 证据"
        with self._session(remediation_id) as (conn, graph, config):
            snapshot = graph.get_state(config)
            if not snapshot.values.get("plan"):
                snapshot = graph.invoke(
                    None if snapshot.next else {
                        "run_id": run.run_id, "remediation_id": remediation_id, "target_service": primary.service,
                        "fault_type": primary.fault_type, "evidence_ids": evidence_ids, "restart_evidence_ids": restart_ids,
                        "query": query, "recorded_query": recorded_query,
                    },
                    config,
                    durability="sync",
                )
            else:
                snapshot = snapshot.values
            return self._view(conn, snapshot)

    def get(self, remediation_id: str) -> dict | None:
        with self._session(remediation_id) as (conn, graph, config):
            state = graph.get_state(config).values
            return self._view(conn, state) if state.get("plan") else None

    def decide(self, remediation_id: str, *, approved: bool, comment: str, plan_version: int, plan_sha256: str) -> dict | None:
        with self._session(remediation_id) as (conn, graph, config):
            snapshot = graph.get_state(config)
            state = snapshot.values
            plan = state.get("plan")
            if plan is None:
                return None
            if plan_version != plan["plan_version"] or not hmac.compare_digest(plan_sha256.encode(), plan["plan_sha256"].encode()):
                raise RemediationConflict("方案版本或指纹不一致，请刷新方案后重试。")
            view = self._view(conn, state)
            prior = state.get("decision")
            if prior and (prior["approved"], prior["comment"]) != (approved, comment):
                raise RemediationConflict("本方案已经记录了不同的审批决定。")
            if plan["action_type"] == "measure":
                raise RemediationConflict("当前方案仅含只读核查建议。")
            if view["ledger"] or (prior and not snapshot.next):
                return view
            if prior:
                # 审批已落盘但尚未进入认领，收到同一决定时继续。
                result = graph.invoke(None, config, durability="sync")
            else:
                if not snapshot.interrupts:
                    graph.invoke(None, config, durability="sync")
                # 审批决定须先提交检查点，后续节点才可提交执行认领。
                result = graph.invoke(
                    Command(resume={"approved": approved, "comment": comment, "at": _now()}),
                    config,
                    durability="sync",
                )
            return self._view(conn, result)

    def chunk(self, remediation_id: str, chunk_id: str) -> dict | None:
        with self._session(remediation_id) as (_, graph, config):
            state = graph.get_state(config).values
            plan = state.get("plan")
            if not plan or not any(item["chunk_id"] == chunk_id for item in plan["recommendations"]):
                return None
            return next(chunk for chunk in state["retrieval"]["chunks"] if chunk["chunk_id"] == chunk_id)
