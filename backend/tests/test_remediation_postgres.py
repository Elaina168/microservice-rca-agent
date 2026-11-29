"""以真实 PostgreSQL 验证处置审批、并发认领和崩溃恢复。"""
from concurrent.futures import ThreadPoolExecutor
import multiprocessing
import os
from pathlib import Path
import threading
import time

from fastapi.testclient import TestClient
import pytest

from app.api.app import create_app
from app.config import AppConfig
from app.models import BudgetLimits, EvidenceItem, FinalReport, InvestigationEvent, RunRecord
from app.storage.run_store import RunStore


pytestmark = pytest.mark.postgres
RUN = "run_re2-tt-9001_remediation"
TARGET = "ts-route-service"
RUN_URL = f"/api/runs/{RUN}/remediation"


def seed_diagnosis(runs_dir: Path, run_id: str = RUN) -> None:
    """写入结构完整的已完成诊断，供审批测试使用。"""
    case_id = "re2-tt-9001"
    timestamp = "2026-11-29T12:00:00Z"
    run = RunRecord(
        run_id=run_id, case_id=case_id, model="scripted/oom", status="completed",
        budgets=BudgetLimits(), created_at=timestamp, completed_at=timestamp,
    )
    evidence = {}
    for eid, tool, locator, snapshot in (
        ("ev_0001", "get_metric", {"file":"metrics.csv","modality":"metrics","column":f"{TARGET}_mem"},
         {"before":{"p95":100},"after":{"p95":180},"unit":"bytes"}),
        ("ev_0002", "search_logs", {"file":"logs.csv","modality":"logs","pattern":"OOMKilled|OutOfMemoryError"},
         {"before":0,"after":3,"delta":3}),
    ):
        evidence[eid] = EvidenceItem(
            evidence_id=eid, case_id=case_id, step=1, tool_name=tool, service=TARGET,
            time_window={"start":100,"end":200,"inject_time":150}, locator=locator,
            summary="脚本化诊断观测", metrics_snapshot=snapshot,
        )
    report = FinalReport(
        run_id=run_id, case_id=case_id, stop_reason="completed", stop_detail="观察到内存上升及 OOM",
        baseline_service_ranks=[TARGET], final_service_ranks=[TARGET], rank_changes=[],
        service_rankings=[{"rank":1,"service":TARGET,"fault_type":"mem","confidence":"high",
                           "rationale":"内存上升及 OOM","evidence_ids":list(evidence)}],
        observations=[{"service":TARGET,"polarity":"supporting",
                       "statement":"内存上升及 OOM","evidence_ids":list(evidence)}],
    )
    store = RunStore(runs_dir)
    store.create_run(run)
    event = InvestigationEvent(
        seq=1, run_id=run_id, case_id=case_id, timestamp=timestamp, event_type="run_completed", step=1,
    )
    store.finalize_run(record=run, events=[event], evidence_map=evidence, report=report)


@pytest.fixture
def config(postgres_dsn, tmp_path):
    runs = tmp_path / "runs"
    seed_diagnosis(runs)
    return AppConfig(database_url=postgres_dsn, runs_dir=runs, live_enabled=False)


def decision(plan, approved=True):
    return {"approved":approved,"comment":"值班验收","plan_version":plan["plan_version"],
            "plan_sha256":plan["plan_sha256"]}


def endpoint(plan):
    return f'/api/remediations/{plan["remediation_id"]}'


def ledger_count(config):
    import psycopg
    with psycopg.connect(config.database_url) as conn:
        return conn.execute("SELECT count(*) FROM action_ledger").fetchone()[0]


def crash_during_approval(config_data, point, marker, plan):
    from unittest.mock import patch
    from langgraph.checkpoint.postgres import PostgresSaver

    put = PostgresSaver.put

    def delayed_put(saver, config, checkpoint, metadata, new_versions):
        if checkpoint["channel_values"].get("decision"):
            time.sleep(1)
        return put(saver, config, checkpoint, metadata, new_versions)

    def execute(_plan):
        marker.write_text("simulated\n", encoding="utf-8")
        return "仅模拟重启"

    def crash_hook(event):
        if event == point:
            os._exit(81)

    app = create_app(AppConfig.model_validate(config_data), dry_run_executor=execute, crash_hook=crash_hook)
    with patch.object(PostgresSaver, "put", delayed_put), TestClient(app) as client:
        client.post(endpoint(plan) + "/decision", json=decision(plan))


def test_plan_restored_approved_and_replayed(config):
    with TestClient(create_app(config)) as client:
        assert client.get("/api/health").json()["config"]["remediation_enabled"] is True
        assert client.get(RUN_URL).status_code == 404
        plan = client.post(RUN_URL, json={}).json()
        assert plan["status"] == "awaiting_approval"
        assert plan["action_type"] == "restart"
        assert plan["retrieval_mode"] == "lexical_fallback"
        assert plan["recommendations"]
        recommended = plan["recommendations"][0]
        assert {"ev_0001", "ev_0002"} <= set(recommended["evidence_ids"])
        chunk = client.get(endpoint(plan) + "/runbook/" + recommended["chunk_id"]).json()
        assert chunk["chunk_id"] == recommended["chunk_id"]

    with TestClient(create_app(config)) as restarted:
        assert restarted.get(RUN_URL).json() == plan
        for invalid in ({"plan_version":2},{"plan_sha256":"0"*64}):
            response = restarted.post(endpoint(plan) + "/decision", json=decision(plan) | invalid)
            assert response.status_code == 409
        assert ledger_count(config) == 0
        result = restarted.post(endpoint(plan) + "/decision", json=decision(plan)).json()
        assert result["status"] == "succeeded"
        assert result["ledger"]["status"] == "succeeded"
        assert result["decision"]["comment"] == "值班验收"
        assert restarted.get(RUN_URL).json() == result
        assert restarted.post(endpoint(plan) + "/decision", json=decision(plan)).json() == result
        assert ledger_count(config) == 1


def test_rejection_does_not_claim(config):
    with TestClient(create_app(config)) as client:
        plan = client.post(RUN_URL).json()
        denied = client.post(endpoint(plan) + "/decision", json=decision(plan, approved=False)).json()
        assert denied["status"] == "rejected"
        assert denied["ledger"] is None and ledger_count(config) == 0
        assert client.get(RUN_URL).json() == denied
        assert client.post(endpoint(plan) + "/decision", json=decision(plan)).status_code == 409


def test_concurrent_approvals_claim_once_across_apps(config):
    calls = []
    lock = threading.Lock()

    def execute(plan):
        with lock:
            calls.append(plan["plan_sha256"])
        time.sleep(0.15)
        return "仅模拟重启"

    with TestClient(create_app(config, dry_run_executor=execute)) as first, TestClient(
        create_app(config, dry_run_executor=execute),
    ) as second:
        plan = first.post(RUN_URL).json()
        url = endpoint(plan) + "/decision"
        barrier = threading.Barrier(6, timeout=10)

        def approve(index):
            barrier.wait()
            return (first if index % 2 else second).post(url, json=decision(plan)).json()

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(approve, range(6)))
        assert all(result["status"] == "succeeded" for result in results)
        assert len({result["ledger"]["action_fingerprint"] for result in results}) == 1
        assert len(calls) == ledger_count(config) == 1


@pytest.mark.parametrize(("point", "execution_started"), [("after_claim", False), ("after_execute", True)])
def test_crash_windows_recover_without_retry(config, tmp_path, point, execution_started):
    with TestClient(create_app(config)) as client:
        plan = client.post(RUN_URL).json()
    marker = tmp_path / "executed.txt"
    child = multiprocessing.get_context("spawn").Process(
        target=crash_during_approval, args=(config.model_dump(), point, marker, plan),
    )
    child.start()
    try:
        child.join(timeout=40)
        assert child.exitcode == 81
    finally:
        if child.is_alive():
            child.terminate()
            child.join(timeout=10)
    assert marker.exists() is execution_started
    assert ledger_count(config) == 1

    def execute_again(_plan):
        pytest.fail("进程崩溃后的台账不得自动重跑")

    with TestClient(create_app(config, dry_run_executor=execute_again)) as restarted:
        view = restarted.get(RUN_URL).json()
        assert view["status"] == "unknown_needs_reconcile"
        assert view["ledger"]["status"] == "unknown_needs_reconcile"
        assert view["decision"]["approved"] is True
        assert view["decision"]["comment"] == "值班验收"
        assert [row["event"] for row in view["audit"]] == [
            "plan_generated", "approved", "claimed", "unknown_needs_reconcile",
        ]
        assert any(row["event"] == "unknown_needs_reconcile" for row in view["audit"])
        assert restarted.post(endpoint(plan) + "/decision", json=decision(plan)).json() == view
        assert marker.exists() is execution_started


def test_recorded_unknown_case_is_hybrid_and_measure_only(config):
    run_url = "/api/runs/replay_re2-tt-0009/remediation"
    with TestClient(create_app(config)) as client:
        result = client.post(run_url).json()
        assert result["status"] == "informational"
        assert result["retrieval_mode"].startswith("hybrid")
        assert result["action_type"] == "measure"
        for row in result["recommendations"]:
            assert row["evidence_ids"] and row["chunk_id"].startswith("rb_")
        assert result["recommendations"]
        assert client.post(endpoint(result) + "/decision", json=decision(result)).status_code == 409
        assert ledger_count(config) == 0


def test_runbook_index_rejects_mismatched_embedding_metadata(postgres_dsn):
    import psycopg
    from app.rag.index import RunbookIndex

    index = RunbookIndex(postgres_dsn)
    index.setup()
    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        conn.execute("UPDATE rca_runbook_embedding_meta SET embedding_model = 'other/model-1024', embedding_dim = 1024")
    with pytest.raises(RuntimeError, match="重建 Runbook 索引"):
        RunbookIndex(postgres_dsn).setup()


def test_dry_run_failure_is_persisted_in_ledger(config):
    from app.agent.remediation_graph import DryRunFailure

    def fail_executor(_plan):
        raise DryRunFailure("模拟目标集群探活失败")

    with TestClient(create_app(config, dry_run_executor=fail_executor)) as client:
        plan = client.post(RUN_URL).json()
        failed = client.post(endpoint(plan) + "/decision", json=decision(plan)).json()
        assert failed["status"] == "failed"
        assert failed["ledger"]["status"] == "failed"
        assert "模拟目标集群探活失败" in failed["ledger"]["detail"]
        assert ledger_count(config) == 1
        assert client.get(RUN_URL).json() == failed


def test_runbook_rerank_degrades_gracefully_on_error(postgres_dsn):
    from app.rag.index import RunbookIndex

    index = RunbookIndex(postgres_dsn)
    index.setup()

    def failing_reranker(_query: str, _hits: list[dict]) -> list[float]:
        raise TimeoutError("simulated rerank timeout")

    result = index.search(
        "ts-order-service cpu 利用率持续打满 100%",
        limit=3,
        fault_type="cpu",
        strategy="hybrid",
        reranker=failing_reranker,
    )
    assert result["chunks"]
    assert result["rerank_degraded"] is True
    assert result["retrieval_mode"] in ("lexical_fallback", "hybrid")
    assert all(hit["rerank_score"] is None for hit in result["chunks"])
